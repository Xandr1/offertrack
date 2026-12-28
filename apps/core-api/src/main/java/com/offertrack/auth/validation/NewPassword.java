package com.offertrack.auth.validation;

import static java.lang.annotation.ElementType.*;
import static java.lang.annotation.RetentionPolicy.RUNTIME;

import jakarta.validation.Constraint;
import jakarta.validation.Payload;
import java.lang.annotation.Retention;
import java.lang.annotation.Target;

@Target({FIELD, METHOD, PARAMETER, RECORD_COMPONENT})
@Retention(RUNTIME)
@Constraint(validatedBy = NewPasswordValidator.class)
public @interface NewPassword {
  String message() default "Choose a less common password";

  Class<?>[] groups() default {};

  Class<? extends Payload>[] payload() default {};
}
