function decimal(value, places, minimum = 0) {
  if (places <= 0) return String(value) + "0".repeat(-places);
  const digits = String(value).padStart(places + 1, "0");
  const fraction = digits.slice(-places).replace(/0+$/, "").padEnd(minimum, "0");
  return digits.slice(0, -places) + (fraction ? "." + fraction : "");
}

/** Display an hourly price in millionths of a dollar. Never bill from the rounded rate. */
export function formatPrice(hourlyMicros) {
  if (!Number.isSafeInteger(hourlyMicros) || hourlyMicros < 0) {
    throw new RangeError("Supply a nonnegative whole number of microdollars per hour.");
  }
  let numerator = BigInt(hourlyMicros), divisor = 3_600_000_000n, places = 0;
  // Scale the quotient into [10, 100) before rounding once, half up.
  while (numerator && numerator < 10n * divisor) {
    numerator *= 10n;
    places++;
  }
  while (numerator >= 100n * divisor) {
    divisor *= 10n;
    places--;
  }
  const rounded = (numerator + divisor / 2n) / divisor;
  const exact = rounded * divisor === numerator;
  const second = decimal(rounded, places, exact ? 0 : Math.max(0, places - Number(rounded === 100n)));
  return (exact ? "" : "about ") + "$" + second + " per second ($" + decimal(hourlyMicros, 6, 2) + " per hour)";
}
