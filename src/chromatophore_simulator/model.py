"""Rendering-independent chromatophore state, with time measured in seconds."""

from dataclasses import dataclass, field
from enum import Enum
from math import exp, isfinite
from random import Random
from types import MappingProxyType

from chromatophore_simulator.dynamics import (
    DYNAMIC_STEP,
    DynamicController,
    DynamicDisplay,
)
from chromatophore_simulator.morphology import DEFAULT_LAYOUT_SEED, generate_layout
from chromatophore_simulator.patterns import Pattern, generate_targets
from chromatophore_simulator.timing import (
    NATURAL_SETTLING_FACTOR,
    NATURAL_SETTLING_THRESHOLD,
    generate_response_profiles,
)

DEFAULT_ROWS = 50
DEFAULT_COLUMNS = 50


class Pigment(Enum):
    """Pigment identity; display colours belong to the renderer, not the model."""

    YELLOW = "Yellow"
    RED = "Red"
    BROWN = "Brown"
    BLACK = "Black"


def _validate_time(value: float) -> None:
    """Validate a duration measured in seconds.

    :param value: Finite, non-negative duration.
    :raises ValueError: If the duration is negative or non-finite.
    """
    if not isfinite(value) or value < 0:
        raise ValueError("Seconds must be finite and non-negative")


@dataclass(frozen=True, slots=True)
class ResponseParameters:
    """Base rates in 1/s and delay in seconds; uniform rates are expansion units/s."""

    # Increase in expansion per simulation second while moving towards a larger target.
    # Expansion spans 0 to 1, so 0.25/s takes four seconds for a full expansion.
    expansion_rate: float = 0.25

    # Decrease in expansion per simulation second while moving towards a smaller target.
    # Both rates are read on every update, so changing them affects movement immediately.
    contraction_rate: float = 0.25

    # Simulation seconds to hold the current size after receiving a changed target.
    # Copied into each cell's countdown by set_target; changing this setting affects
    # future target changes, not countdowns already running. Zero means no waiting.
    response_delay: float = 0.0

    def __post_init__(self) -> None:
        """Reject non-positive/non-finite rates and negative/non-finite delay.

        :raises ValueError: If a rate or delay is invalid.
        """
        for rate in (self.expansion_rate, self.contraction_rate):
            if not isfinite(rate) or rate <= 0:
                raise ValueError("Response rates must be finite and greater than zero")

        _validate_time(self.response_delay)


def _validate_expansion(value: float) -> None:
    """Validate a normalised expansion value.

    :param value: Requested expansion in the inclusive range [0, 1].
    :raises ValueError: If the value is non-finite or outside the range.
    """
    if not isfinite(value) or not 0.0 <= value <= 1.0:
        raise ValueError("Expansion must be finite and between 0 and 1")


@dataclass(slots=True)
class Chromatophore:
    """One pigment organ; its grid position is stored by the owning field."""

    expansion: float = 0.0
    target_expansion: float = 0.0

    # Pigment stays the same during transitions; only its visible radius changes.
    # Brown remains the default for individually constructed cells.
    pigment: Pigment = Pigment.BROWN

    _delay_remaining: float = field(default=0.0, init=False, repr=False)

    def __post_init__(self) -> None:
        """Reject invalid initial expansion, target or pigment values.

        :raises ValueError: If an expansion or pigment is invalid.
        """
        _validate_expansion(self.expansion)
        _validate_expansion(self.target_expansion)
        if not isinstance(self.pigment, Pigment):
            raise ValueError("Pigment must be a member of Pigment")

    def set_target(self, expansion: float, response_delay: float = 0.0) -> None:
        """Change the target without immediately changing visible expansion.

        :param expansion: Normalised target in [0, 1].
        :param response_delay: Non-negative seconds to wait before moving.
        :raises ValueError: If expansion or delay is invalid.
        """
        _validate_expansion(expansion)
        _validate_time(response_delay)
        if expansion == self.target_expansion:
            return

        self.target_expansion = expansion
        self._delay_remaining = response_delay if expansion != self.expansion else 0.0

    def update(
        self,
        elapsed_seconds: float,
        response: ResponseParameters,
        rate_scale: float = 1.0,
        natural_timing: bool = False,
    ) -> None:
        """Wait out latency, then move towards the target without overshooting.

        A changed target holds the current size during its delay. Repeated targets
        do not restart that delay. Rate changes affect the next movement update.

        :param elapsed_seconds: Finite, non-negative simulation time to advance.
        :param response: Base rates; natural mode reaches 99% of a step in 1/rate seconds.
        :param rate_scale: Positive dimensionless local timing multiplier.
        :param natural_timing: Use exponential settling rather than constant-speed motion.
        :raises ValueError: If elapsed time, scale or timing mode is invalid.
        """
        _validate_time(elapsed_seconds)
        if (
            not isfinite(rate_scale)
            or rate_scale <= 0
            or type(natural_timing) is not bool
        ):
            raise ValueError(
                "Rate scale must be positive and timing mode must be boolean"
            )

        # Consume the waiting portion first, without letting the countdown go negative.
        # If the delay expires partway through this update, only the leftover time
        # contributes to movement (e.g. 0.1 s elapsed minus 0.04 s waiting = 0.06 s moving).
        waiting_seconds = min(elapsed_seconds, self._delay_remaining)
        self._delay_remaining -= waiting_seconds
        moving_seconds = elapsed_seconds - waiting_seconds

        # The sign tells us which way to move: positive means expand, negative means
        # contract. Read the current rate each update so speed changes apply immediately.
        difference = self.target_expansion - self.expansion
        rate = response.expansion_rate if difference > 0 else response.contraction_rate

        # Natural motion integrates exponential settling exactly for this target.
        # Uniform mode instead limits travel by rate × elapsed seconds. Neither
        # curve depends on the rendering frame rate; dynamic targets use fixed steps.
        if natural_timing:
            if moving_seconds <= 0:
                return

            remaining = difference * exp(
                -rate * rate_scale * NATURAL_SETTLING_FACTOR * moving_seconds
            )
            self.expansion = (
                self.target_expansion
                if abs(remaining) <= NATURAL_SETTLING_THRESHOLD
                else self.target_expansion - remaining
            )
            return

        maximum_change = rate * rate_scale * moving_seconds

        # Snap to the target when the remaining distance fits within this step. This
        # prevents overshoot and ensures we finish exactly at the requested expansion.
        # Otherwise take the full allowed step in the required direction; while waiting,
        # maximum_change is zero, so the current expansion remains unchanged.
        if abs(difference) <= maximum_change:
            self.expansion = self.target_expansion
        elif difference > 0:
            self.expansion += maximum_change
        else:
            self.expansion -= maximum_change


class ChromatophoreField:
    """Logical row-major targets with fixed, irregular physical organ geometry."""

    def __init__(
        self,
        rows: int = DEFAULT_ROWS,
        columns: int = DEFAULT_COLUMNS,
        response: ResponseParameters = ResponseParameters(),
        layout_seed: int = DEFAULT_LAYOUT_SEED,
    ) -> None:
        """Create contracted organs with a reproducible irregular layout.

        :param rows: Positive number of rows.
        :param columns: Positive number of columns.
        :param response: Validated response settings; may be replaced during a run.
        :param layout_seed: Unsigned 32-bit seed for fixed organ morphology.
        :raises ValueError: If a dimension or layout seed is invalid.
        """
        if any(type(size) is not int or size <= 0 for size in (rows, columns)):
            raise ValueError("Field dimensions must be positive integers")

        self.rows = rows
        self.columns = columns
        self.response = response

        self.geometry = generate_layout(rows, columns, layout_seed)
        pigments = tuple(Pigment)
        self.cells = tuple(
            Chromatophore(pigment=pigments[organ.pigment_index])
            for organ in self.geometry
        )
        self.response_profiles = generate_response_profiles(self.geometry, layout_seed)
        self._natural_timing = False
        self.target_description = "Contracted"
        self.dynamic: DynamicController | None = None
        self._dynamic_remainder = 0.0
        self._pigment_levels = {pigment: 1.0 for pigment in Pigment}
        self._source_targets = tuple(0.0 for _ in self.cells)

    @property
    def natural_timing(self) -> bool:
        """Return whether smooth, locally coordinated timing is enabled."""
        return self._natural_timing

    def set_natural_timing(self, enabled: bool) -> None:
        """Switch response kinetics without retargeting cells or resetting signal history.

        Existing rates and delay countdowns remain unchanged, as do held sizes.

        :param enabled: True for smooth local profiles; False for uniform linear motion.
        :raises ValueError: If enabled is not boolean.
        """
        if type(enabled) is not bool:
            raise ValueError("Natural timing must be boolean")

        self._natural_timing = enabled

    def _advance_cells(self, elapsed_seconds: float) -> None:
        """Apply current kinetics to every organ without generating new targets.

        :param elapsed_seconds: Validated non-negative simulation duration.
        """
        for cell, profile in zip(self.cells, self.response_profiles, strict=True):
            scale = 1.0
            if self._natural_timing:
                scale = (
                    profile.expansion_scale
                    if cell.target_expansion > cell.expansion
                    else profile.contraction_scale
                )

            cell.update(elapsed_seconds, self.response, scale, self._natural_timing)

    @property
    def pigment_levels(self) -> MappingProxyType[Pigment, float]:
        """Return a read-only view of group target multipliers in [0, 1]."""
        return MappingProxyType(self._pigment_levels)

    def set_pigment_level(self, pigment: Pigment, level: float) -> None:
        """Scale one pigment group's targets without changing current sizes.

        Static targets retain their original source values, so repeated changes
        never compound. Dynamic targets use the level on their next signal update.
        A held field uses its frozen sizes as the new static source.

        :param pigment: Group to control, retaining each organ's fixed identity.
        :param level: Finite multiplier in [0, 1]; 1 preserves the source pattern.
        :raises ValueError: If pigment or level is invalid; state is unchanged.
        """
        if not isinstance(pigment, Pigment):
            raise ValueError("Pigment must be a member of Pigment")

        _validate_expansion(level)
        if level == self._pigment_levels[pigment]:
            return

        self._pigment_levels[pigment] = level
        if self.dynamic is None:
            for cell, source in zip(self.cells, self._source_targets, strict=True):
                if cell.pigment is pigment:
                    cell.set_target(source * level, self.response.response_delay)

            if self.target_description == "Held":
                self.target_description = "Pigment mix"

    def reset_pigment_levels(self) -> None:
        """Restore all group levels to 1, preserving current sizes and display phase."""
        for pigment in Pigment:
            self.set_pigment_level(pigment, 1.0)

    def start_dynamic(
        self, display: DynamicDisplay, random_source: Random | None = None
    ) -> None:
        """Start a display from its initial phase without changing current sizes.

        :param display: Animated display to select or restart.
        :param random_source: Optional seeded generator for dynamic mottle.
        :raises ValueError: If the display is invalid.
        """
        controller = DynamicController(display, self.rows, self.columns, random_source)
        self.hold()
        self.dynamic = controller
        self.target_description = display.value

    def hold(self) -> None:
        """Stop animation targets and hold every cell at its current expansion."""
        self.dynamic = None
        self._dynamic_remainder = 0.0
        for cell in self.cells:
            cell.set_target(cell.expansion, 0.0)

        self._source_targets = tuple(cell.expansion for cell in self.cells)
        self.target_description = "Held"

    def set_targets(self, targets: tuple[float, ...]) -> None:
        """Assign a complete target field without replacing cells or current sizes.

        Validate all targets before mutation so invalid input leaves the field intact.
        Each changed target starts that cell's configured response delay.

        :param targets: Row-major expansion values, one per cell.
        :raises ValueError: If the count or any expansion value is invalid.
        """
        if len(targets) != len(self.cells):
            raise ValueError("Target count must match the number of cells")

        for target in targets:
            _validate_expansion(target)

        self.dynamic = None
        self._source_targets = tuple(targets)
        for cell, target in zip(self.cells, self._source_targets, strict=True):
            cell.set_target(
                target * self._pigment_levels[cell.pigment],
                self.response.response_delay,
            )

        self.target_description = "Custom"

    def apply_pattern(self, pattern: Pattern, random_source: Random) -> None:
        """Calculate a pattern once, then let normal updates animate towards it.

        :param pattern: Predefined pattern to select.
        :param random_source: Caller-owned random generator for mottle.
        :raises ValueError: If the pattern is invalid.
        """
        self.set_targets(
            generate_targets(pattern, self.rows, self.columns, random_source)
        )
        self.target_description = pattern.value

    def set_expansion(self, expansion: float) -> None:
        """Set every cell's target expansion, preserving its current state.

        :param expansion: Normalised target in [0, 1].
        :raises ValueError: If expansion is invalid; no cells are changed.
        """
        _validate_expansion(expansion)
        self.set_targets(tuple(expansion for _ in self.cells))
        self.target_description = f"Uniform {expansion:.0%}"

    def randomise(self, random_source: Random) -> None:
        """Assign independent uniformly distributed targets in [0, 1).

        :param random_source: Random generator, optionally seeded by the caller.
        """
        self.set_targets(tuple(random_source.random() for _ in self.cells))
        self.target_description = "Randomise"

    def update(self, elapsed_seconds: float) -> None:
        """Advance independent cell delays and movement using current rates.

        :param elapsed_seconds: Finite, non-negative time since the previous update.
        :raises ValueError: If elapsed time is negative or non-finite.
        """
        _validate_time(elapsed_seconds)
        if self.dynamic is not None:
            # Fixed-size substeps make both signal sampling and cell response stable
            # across frame rates; retain the fractional remainder for the next frame.
            self._dynamic_remainder += elapsed_seconds
            steps = int((self._dynamic_remainder + 1e-12) / DYNAMIC_STEP)
            self._dynamic_remainder = max(
                0.0, self._dynamic_remainder - steps * DYNAMIC_STEP
            )
            for _ in range(steps):
                targets = self.dynamic.advance(
                    DYNAMIC_STEP, self.response.response_delay
                )
                if targets is not None:
                    for cell, target in zip(self.cells, targets, strict=True):
                        cell.set_target(
                            target * self._pigment_levels[cell.pigment], 0.0
                        )

                self._advance_cells(DYNAMIC_STEP)

            return

        self._advance_cells(elapsed_seconds)
