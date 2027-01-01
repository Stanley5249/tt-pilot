import { expect, test } from "bun:test";
import { show } from "../web/value.js";

test("rounding a fraction to an integer preserves its trailing zeros", () => {
  expect(show(100000.1)).toBe("100000");
  expect(show(123450.1)).toBe("123450");
  expect(show(-123449.9)).toBe("-123450");
  expect(show(999999.9)).toBe("1000000");
});

test("shorten fractions without rounding integers or small measurements", () => {
  expect(show(1.230001)).toBe("1.23");
  expect(show(123.45678)).toBe("123.457");
  expect(show(123456700)).toBe("123456700");
  expect(show(0.000123456789)).toBe("0.000123456789");
  expect(show(null)).toBe("NULL");
});
