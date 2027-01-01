/** Keep integers exact and round ordinary fractions to about six significant digits. */
export function show(value) {
  if (value == null) return "NULL";
  if (typeof value === "number" && !Number.isInteger(value)) {
    const magnitude = Math.abs(value);
    if (magnitude >= 1e-3 && magnitude < 1e9) {
      const places = Math.max(0, 5 - Math.floor(Math.log10(magnitude)));
      return String(Number(value.toFixed(places)));
    }
  }
  return typeof value === "object" ? JSON.stringify(value) : String(value);
}
