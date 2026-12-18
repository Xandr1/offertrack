package com.offertrack.auth.dto;

import com.offertrack.auth.validation.NewPassword;
import jakarta.validation.constraints.NotBlank;

public record ResetPasswordRequest(
    @NotBlank(message = "Token is required") String token, @NewPassword String newPassword) {
  @Override
  public String toString() {
    return "ResetPasswordRequest[redacted]";
  }
}
