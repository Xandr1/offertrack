package com.offertrack.auth.validation;

import jakarta.validation.ConstraintValidator;
import jakarta.validation.ConstraintValidatorContext;
import java.util.Locale;
import java.util.Set;

public final class NewPasswordValidator implements ConstraintValidator<NewPassword, String> {
  // Independently curated examples; see docs/auth-security-rollout.md for provenance and scope.
  private static final Set<String> BLOCKED =
      Set.of(
          "123456",
          "123456789",
          "password",
          "password1",
          "password123",
          "password123!",
          "qwerty123",
          "welcome1",
          "qwerty",
          "123456789012345",
          "1234567890123456",
          "111111111111111",
          "aaaaaaaaaaaaaaa",
          "passwordpassword",
          "password123456789",
          "qwertyuiopasdfgh",
          "iloveyouiloveyou",
          "correcthorsebatterystaple",
          "offertrackpassword",
          "offertrack123456",
          "offertrackadmin123",
          "welcomeoffertrack");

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
