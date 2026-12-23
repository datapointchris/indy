"""Text indy did not write, made safe to print: file contents, paths, symbols, labels and error messages."""

import re

from rich.markup import escape

# OSC up to its BEL or ST, CSI to its final byte, any other ESC sequence, then each C0 or C1 byte
# but newline and tab. Rich drops only BEL, BS, VT, FF and CR, so an indexed file printed as it is
# could set the clipboard, retitle the window or hide the lines around it.
CONTROL_SEQUENCE = re.compile(
    r'\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?|(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]|\x1b[ -/]*[0-~]|[\x00-\x08\x0b-\x1f\x7f-\x9f]'
)


def strip_control_sequences(text: str) -> str:
    """text with nothing left in it that a terminal would act on. Newlines and tabs stay."""
    return CONTROL_SEQUENCE.sub('', text)


def literal_markup(value: object) -> str:
    """value as Rich markup that prints it as plain characters, so a `[` in it is never read as a style tag."""
    return escape(strip_control_sequences(str(value)))
