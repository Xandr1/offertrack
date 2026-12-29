package com.offertrack.auth.validation;

import jakarta.validation.ConstraintValidator;
import jakarta.validation.ConstraintValidatorContext;
import java.nio.charset.StandardCharsets;

public final class PasswordByteLengthValidator
    implements ConstraintValidator<PasswordByteLength, String> {
  @Override
  public boolean isValid(String value, ConstraintValidatorContext context) {
    String error = lengthError(value);
    if (error == null) return true;
    context.disableDefaultConstraintViolation();
    context.buildConstraintViolationWithTemplate(error).addConstraintViolation();
    return false;
  }

  static String lengthError(String value) {
    if (value == null) return null;
    if (!StandardCharsets.UTF_8.newEncoder().canEncode(value))
      return "Password must contain valid Unicode";
    return value.getBytes(StandardCharsets.UTF_8).length > 72 ? "Password is too long" : null;
  }
}
