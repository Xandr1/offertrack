package com.offertrack.auth.validation;

import jakarta.validation.ConstraintValidator;
import jakarta.validation.ConstraintValidatorContext;
import java.util.Locale;
import java.util.Set;

public final class NewPasswordValidator implements ConstraintValidator<NewPassword, String> {
  // Independently curated examples; see docs/auth-security-rollout.md for provenance and scope.
  private static final Set<String> BLOCKED =
      Set.of(
          "a1234567",
          "a12345678",
          "a123456789",
          "abc12345",
          "abc123456",
          "abcd1234",
          "abcdefg1",
          "abcdef123",
          "1234abcd",
          "1234567a",
          "12345678a",
          "123456abc",
          "1q2w3e4r",
          "1q2w3e4r5t",
          "qwerty12",
          "qwerty123",
          "qwerty1234",
          "passw0rd",
          "p@ssw0rd",
          "password1",
          "password1!",
          "password12",
          "password123",
          "password123!",
          "password1234",
          "password12345",
          "password123456",
          "password123456789",
          "welcome1",
          "welcome123",
          "admin123",
          "admin1234",
          "letmein1",
          "iloveyou1",
          "offertrack1",
          "offertrack1!",
          "offertrack12",
          "offertrack123",
          "offertrack123!",
          "offertrack1234",
          "offertrack12345",
          "offertrack123456",
          "offertrack2025",
          "offertrack2026",
          "offertrack2027",
          "offertrackadmin123",
          "offertrackpassword1");

  @Override
  public boolean isValid(String value, ConstraintValidatorContext context) {
    String error = validationError(value);
    if (error == null) return !BLOCKED.contains(value.toLowerCase(Locale.ROOT));
    context.disableDefaultConstraintViolation();
    context.buildConstraintViolationWithTemplate(error).addConstraintViolation();
    return false;
  }

  private static String validationError(String value) {
    if (value == null || value.isEmpty()) return "Password is required";
    int length = value.codePointCount(0, value.length());
    if (length > 64) return "Password is too long";
    String byteError = PasswordByteLengthValidator.lengthError(value);
    if (byteError != null) return byteError;
    // HTML password inputs cannot round-trip carriage returns or line feeds.
    if (value.indexOf('\r') >= 0 || value.indexOf('\n') >= 0)
      return "Password must not contain line breaks";
    if (length < 8) return "Use at least 8 characters";
    if (value.codePoints().noneMatch(Character::isLetter)) return "Include at least 1 letter";
    if (value.codePoints().noneMatch(Character::isDigit)) return "Include at least 1 number";
    return null;
  }
}
