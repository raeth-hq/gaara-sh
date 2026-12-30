"""Display prices from the hourly rate, without floating point arithmetic."""


def _decimal(value, places, minimum=0):
    if places <= 0:
        return str(value) + "0" * -places
    digits = str(value).zfill(places + 1)
    fraction = digits[-places:].rstrip("0").ljust(minimum, "0")
    return digits[:-places] + ("." + fraction if fraction else "")


def format_price(hourly_micros: int) -> str:
    """Display an hourly price in millionths of a dollar. Never bill from the rounded rate."""
    if type(hourly_micros) is not int or hourly_micros < 0:
        raise ValueError("Supply a nonnegative whole number of microdollars per hour.")
    numerator, divisor, places = hourly_micros, 3_600_000_000, 0
    # Scale the quotient into [10, 100) before rounding once, half up.
    while numerator and numerator < 10 * divisor:
        numerator *= 10
        places += 1
    while numerator >= 100 * divisor:
        divisor *= 10
        places -= 1
    rounded = (numerator + divisor // 2) // divisor
    exact = rounded * divisor == numerator
    second = _decimal(rounded, places, 0 if exact else max(0, places - int(rounded == 100)))
    return ("" if exact else "about ") + f"${second} per second (${_decimal(hourly_micros, 6, 2)} per hour)"
