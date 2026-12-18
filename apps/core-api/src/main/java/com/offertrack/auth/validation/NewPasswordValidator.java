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
    if (value == null || value.isBlank()) return true; // Presence is checked separately.
    // HTML password inputs cannot round-trip carriage returns or line feeds.
    if (value.indexOf('\r') >= 0 || value.indexOf('\n') >= 0) {
      context.disableDefaultConstraintViolation();
      context
          .buildConstraintViolationWithTemplate("Password must not contain line breaks")
          .addConstraintViolation();
      return false;
    }
    if (value.codePoints().allMatch(c -> Character.isWhitespace(c) || Character.isSpaceChar(c))) {
      context.disableDefaultConstraintViolation();
      context.buildConstraintViolationWithTemplate("Password is required").addConstraintViolation();
      return false;
    }
    int length = value.codePointCount(0, value.length());
    if (length < 15 || length > 64) {
      context.disableDefaultConstraintViolation();
      context
          .buildConstraintViolationWithTemplate(
              length < 15
                  ? "Password must be at least 15 characters"
                  : "Password must be at most 64 characters")
          .addConstraintViolation();
      return false;
    }
    return !BLOCKED.contains(value.toLowerCase(Locale.ROOT));
  }
}
