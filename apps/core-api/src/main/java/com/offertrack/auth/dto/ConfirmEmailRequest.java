package com.offertrack.auth.dto;

import jakarta.validation.constraints.NotBlank;

public record ConfirmEmailRequest(@NotBlank(message = "Token is required") String token) {
  @Override
  public String toString() {
    return "ConfirmEmailRequest[redacted]";
  }
}
