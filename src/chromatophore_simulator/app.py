"""Application lifecycle and input dispatch for the chromatophore simulator."""

from dataclasses import replace
from importlib.resources import files
from random import Random

import pygame

from chromatophore_simulator.dynamics import DynamicDisplay
from chromatophore_simulator.model import (
    ChromatophoreField,
    Pigment,
    ResponseParameters,
)
from chromatophore_simulator.patterns import Pattern
from chromatophore_simulator.reflection import ANGLE_PRESETS, ReflectionSettings
from chromatophore_simulator.timing import NATURAL_REFERENCE_RATE
from chromatophore_simulator.view import (
    DYNAMIC_SHORTCUTS,
    PATTERN_SHORTCUTS,
    WINDOW_SIZE,
    Command,
    DynamicAction,
    FieldView,
    PigmentAction,
    ReflectionAction,
    TimingAction,
    ViewMode,
)

TARGET_FRAMES_PER_SECOND = 60
MAXIMUM_FRAME_SECONDS = 0.1
RATE_PRESETS = (0.25, 0.5, 1.0, 2.0, 4.0)
PIGMENT_LEVEL_PRESETS = (0.0, 0.25, 0.5, 0.75, 1.0)
DELAY_PRESETS = (0.0, 0.25, 0.5, 1.0, 2.0)


def _next_preset(current: float, presets: tuple[float, ...]) -> float:
    """Select the next greater preset, wrapping at the maximum.

    :param current: Current parameter value, which may lie between presets.
    :param presets: Non-empty, ascending sequence of supported UI values.
    :return: Next available value.
    """
    return next((value for value in presets if value > current), presets[0])


def apply_command(
    field: ChromatophoreField,
    command: Command
    | Pattern
    | DynamicDisplay
    | DynamicAction
    | Pigment
    | PigmentAction
    | TimingAction,
    random_source: Random,
) -> None:
    """Apply a global command to the existing population.

    :param field: Field whose targets will be updated.
    :param command: User-selected action.
    :param random_source: Generator used for random targets.
    """
    if command is TimingAction.TOGGLE:
        field.set_natural_timing(not field.natural_timing)
        return

    if isinstance(command, Pigment):
        field.set_pigment_level(
            command, _next_preset(field.pigment_levels[command], PIGMENT_LEVEL_PRESETS)
        )
        return

    if command is PigmentAction.RESET:
        field.reset_pigment_levels()
        return

    if isinstance(command, DynamicDisplay):
        field.start_dynamic(command, random_source)
        return

    if command is DynamicAction.HOLD:
        field.hold()
        return

    if command is DynamicAction.SPEED:
        if field.dynamic is not None:
            field.dynamic.speed = _next_preset(
                field.dynamic.speed, (0.5, 1.0, 2.0, 4.0)
            )

        return

    if isinstance(command, Pattern):
        field.apply_pattern(command, random_source)
        return

    match command:
        case Command.EXPAND:
            field.set_expansion(1.0)
        case Command.CONTRACT:
            field.set_expansion(0.0)
        case Command.RANDOMISE:
            field.randomise(random_source)
        case Command.EXPANSION_RATE:
            field.response = replace(
                field.response,
                expansion_rate=_next_preset(
                    field.response.expansion_rate, RATE_PRESETS
                ),
            )
        case Command.CONTRACTION_RATE:
            field.response = replace(
                field.response,
                contraction_rate=_next_preset(
                    field.response.contraction_rate, RATE_PRESETS
                ),
            )
        case Command.RESPONSE_DELAY:
            field.response = replace(
                field.response,
                response_delay=_next_preset(
                    field.response.response_delay, DELAY_PRESETS
                ),
            )


def handle_event(
    event: pygame.event.Event,
    field: ChromatophoreField,
    view: FieldView,
    random_source: Random,
) -> bool:
    """Dispatch keyboard and left-click commands, or request shutdown.

    :param event: Pygame event to process.
    :param field: Simulation receiving commands.
    :param view: Control layout used for mouse hit testing.
    :param random_source: Generator used for random targets.
    :return: False for window close or Escape, otherwise True.
    """
    command = None
    if event.type == pygame.QUIT:
        return False

    if event.type == pygame.KEYDOWN:
        if event.key == pygame.K_ESCAPE:
            return False

        if event.key == pygame.K_TAB:
            view.toggle_mode()
            return True

        command = {
            pygame.K_e: Command.EXPAND,
            pygame.K_c: Command.CONTRACT,
            pygame.K_r: Command.RANDOMISE,
            pygame.K_1: Command.EXPANSION_RATE,
            pygame.K_2: Command.CONTRACTION_RATE,
            pygame.K_3: Command.RESPONSE_DELAY,
            pygame.K_SPACE: DynamicAction.HOLD,
            pygame.K_4: DynamicAction.SPEED,
            pygame.K_5: Pigment.YELLOW,
            pygame.K_6: Pigment.RED,
            pygame.K_7: Pigment.BROWN,
            pygame.K_8: Pigment.BLACK,
            pygame.K_0: PigmentAction.RESET,
            pygame.K_9: TimingAction.TOGGLE,
            pygame.K_a: ReflectionAction.VIEW,
            pygame.K_i: ReflectionAction.LIGHT,
            pygame.K_o: ReflectionAction.RESET,
        }.get(event.key)
        if command is None:
            command = {
                pygame.key.key_code(shortcut.lower()): pattern
                for pattern, shortcut in (*PATTERN_SHORTCUTS, *DYNAMIC_SHORTCUTS)
            }.get(event.key)
    elif event.type == pygame.MOUSEBUTTONDOWN and event.button == 1:
        command = view.command_at(event.pos)

    if isinstance(command, ReflectionAction):
        # Optical controls belong to the view, so Hold, cell delays and phase are untouched.
        view_angle, light_angle = (
            view.reflection.view_angle,
            view.reflection.light_angle,
        )
        if command is ReflectionAction.VIEW:
            view_angle = _next_preset(view_angle, ANGLE_PRESETS)
        elif command is ReflectionAction.LIGHT:
            light_angle = _next_preset(light_angle, ANGLE_PRESETS)
        else:
            view_angle = light_angle = 0.0

        view.reflection = ReflectionSettings(view_angle, light_angle)
    elif isinstance(command, ViewMode):
        # Presentation belongs to the view; switching never reissues model targets.
        view.mode = command
    elif command is not None:
        apply_command(field, command, random_source)

    return True


def main() -> None:
    """Run the graphical simulator until the user closes it; always release SDL."""
    try:
        # Initialise only the display and text systems; this simulation needs no audio.
        pygame.display.init()
        pygame.font.init()

        # Load the bundled icon through package resources so launching from another
        # working directory (or an installed package) still finds the same artwork.
        icon_resource = files("chromatophore_simulator").joinpath(
            "assets/cuttlefish.png"
        )
        with icon_resource.open("rb") as icon_file:
            # Set before window creation; SDL also uses this for the macOS Dock.
            pygame.display.set_icon(pygame.image.load(icon_file, "cuttlefish.png"))

        # The display surface is the drawing destination shared with the renderer.
        surface = pygame.display.set_mode(WINDOW_SIZE)
        pygame.display.set_caption("Chromatophore Simulator — Dynamic Displays")

        # Keep model state separate from drawing. Both objects persist across frames,
        # so commands change the existing population rather than rebuilding the field.
        view = FieldView(surface)
        field = ChromatophoreField(
            response=ResponseParameters(NATURAL_REFERENCE_RATE, NATURAL_REFERENCE_RATE)
        )
        field.set_natural_timing(True)
        random_source = Random()

        # Randomise targets, not current sizes: the initially contracted cells animate
        # into the opening display using the same update logic as later user commands.
        field.randomise(random_source)
        clock = pygame.time.Clock()
        running = True
        while running:
            # tick limits the frame rate and reports elapsed milliseconds; divide by
            # 1000 because model rates and delays use seconds. Cap unusually long frames
            # so returning from suspension advances only a small amount of simulation
            # time, preserving visible transitions instead of jumping to their end.
            elapsed_seconds = min(
                clock.tick(TARGET_FRAMES_PER_SECOND) / 1000, MAXIMUM_FRAME_SECONDS
            )

            # Process queued input before updating, allowing new targets or response
            # settings to take effect in this frame. A close request stops event handling.
            for event in pygame.event.get():
                if not handle_event(event, field, view, random_source):
                    running = False
                    break

            if running:
                # Advance the model, draw its resulting state, then present the finished
                # frame. draw writes to the surface; flip makes that frame visible.
                # get_fps supplies a measured diagnostic, not the simulation time step.
                field.update(elapsed_seconds)
                view.draw(field, clock.get_fps())
                pygame.display.flip()
    finally:
        # Release Pygame resources on both normal exit and errors, including failures
        # during startup. Exceptions still propagate after cleanup for diagnosis.
        pygame.quit()
