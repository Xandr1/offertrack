package com.offertrack.auth;

import java.time.Duration;

public enum AuthMailPurpose {
  EMAIL_VERIFICATION(Duration.ofHours(24), AuthTokenPurpose.EMAIL_VERIFICATION),
  PASSWORD_RESET(Duration.ofHours(1), AuthTokenPurpose.PASSWORD_RESET),
  PASSWORD_CHANGED(Duration.ofHours(24), null);

  private final Duration lifetime;
  private final AuthTokenPurpose tokenPurpose;

  AuthMailPurpose(Duration lifetime, AuthTokenPurpose tokenPurpose) {
    this.lifetime = lifetime;
    this.tokenPurpose = tokenPurpose;
  }

  Duration lifetime() {
    return lifetime;
  }

  AuthTokenPurpose tokenPurpose() {
    return tokenPurpose;
  }
}
