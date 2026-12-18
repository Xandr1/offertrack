package com.offertrack.auth.validation;

import static java.lang.annotation.ElementType.*;
import static java.lang.annotation.RetentionPolicy.RUNTIME;

import jakarta.validation.Constraint;
import jakarta.validation.Payload;
import jakarta.validation.constraints.NotBlank;
import java.lang.annotation.Retention;
import java.lang.annotation.Target;

@Target({FIELD, METHOD, PARAMETER, RECORD_COMPONENT})
@Retention(RUNTIME)
@NotBlank(message = "Password is required")
@PasswordByteLength
@Constraint(validatedBy = NewPasswordValidator.class)
public @interface NewPassword {
  String message() default "Password is too common or predictable. Choose a different password";

  Class<?>[] groups() default {};

  Class<? extends Payload>[] payload() default {};
}
