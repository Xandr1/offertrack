package com.offertrack.auth.dto;

import com.offertrack.auth.validation.NewPassword;
import jakarta.validation.constraints.NotBlank;
import jakarta.validation.constraints.Pattern;
import jakarta.validation.constraints.Size;

public record VerifyEmailRequest(
    @NotBlank(message = "Token is required") String token,
    @NewPassword String newPassword,
    @Size(max = 100, message = "Name must be at most 100 characters")
        @Pattern(regexp = "[^\\x00]*", message = "Name must be valid")
        String name) {
  @Override
  public String toString() {
    return "VerifyEmailRequest[redacted]";
  }
}
