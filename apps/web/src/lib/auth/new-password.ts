export const passwordHelp =
  "Use a unique password with at least 8 characters, including at least 1 letter and 1 number";

// Keep the common-password list in Core. Never trim, normalize or truncate the input.
export function newPasswordError(value: string): string | null {
  if (!value) return "Password is required";
  const length = Array.from(value).length;
  if (length > 64 || new Blob([value]).size > 72) return "Password is too long";
  if (/\p{Cs}/u.test(value)) return "Password must contain valid Unicode";
  if (/[\r\n]/.test(value)) return "Password must not contain line breaks";
  if (length < 8) return "Use at least 8 characters";
  if (!/\p{L}/u.test(value)) return "Include at least 1 letter";
  if (!/\p{Nd}/u.test(value)) return "Include at least 1 number";
  return null;
}
