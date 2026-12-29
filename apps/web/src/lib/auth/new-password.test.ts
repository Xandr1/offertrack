import { newPasswordError } from "./new-password";

it.each([
  ["a1" + "😀".repeat(5), "Use at least 8 characters"],
  ["Ж١" + "😀".repeat(6), null],
  ["a".repeat(63) + "1", null],
  ["a".repeat(64) + "1", "Password is too long"],
  ["a".repeat(11) + "1" + "😀".repeat(15), null],
  ["a".repeat(12) + "1" + "😀".repeat(15), "Password is too long"],
  ["1!234567", "Include at least 1 letter"],
  ["abcde²fg", "Include at least 1 number"],
  [" a2 b!c ", null],
  ["abcd1\refg", "Password must not contain line breaks"],
  ["abcd1\ud800efg", "Password must contain valid Unicode"],
])("checks Unicode password boundaries (%#)", (value, message) => {
  expect(newPasswordError(value!)).toBe(message);
});
