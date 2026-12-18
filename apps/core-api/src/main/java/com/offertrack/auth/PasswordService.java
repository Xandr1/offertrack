package com.offertrack.auth;

import java.util.UUID;
import org.springframework.security.crypto.bcrypt.BCryptPasswordEncoder;
import org.springframework.security.crypto.password.PasswordEncoder;
import org.springframework.stereotype.Service;

@Service
public class PasswordService {
  private final PasswordEncoder passwordEncoder;
  private final String dummyHash;

  public PasswordService() {
    this(new BCryptPasswordEncoder());
  }

  PasswordService(PasswordEncoder passwordEncoder) {
    this.passwordEncoder = passwordEncoder;
    this.dummyHash = passwordEncoder.encode(UUID.randomUUID().toString());
  }

  public String hash(String rawPassword) {
    return passwordEncoder.encode(rawPassword);
  }

  public boolean matches(String rawPassword, String passwordHash) {
    boolean matches =
        passwordEncoder.matches(rawPassword, passwordHash == null ? dummyHash : passwordHash);
    return passwordHash != null && matches;
  }
}
