package com.offertrack.auth.dto;

import com.offertrack.auth.validation.PasswordByteLength;
import jakarta.validation.constraints.Email;
import jakarta.validation.constraints.NotBlank;
import jakarta.validation.constraints.Size;

public record LoginRequest(
    @Email(message = "Email must be valid")
        @NotBlank(message = "Email is required")
        @Size(max = 255, message = "Email must be at most 255 characters")
        String email,
    @NotBlank(message = "Password is required") @PasswordByteLength String password) {
  @Override
  public String toString() {
    return "LoginRequest[redacted]";
  }
}
