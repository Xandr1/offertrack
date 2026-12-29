package com.offertrack.auth;

import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.NoSuchAlgorithmException;
import java.security.SecureRandom;
import java.time.Clock;
import java.time.Duration;
import java.time.OffsetDateTime;
import java.util.Base64;
import java.util.HexFormat;
import java.util.Optional;
import java.util.UUID;
import org.springframework.stereotype.Service;

@Service
public class AuthTokenService {
  static final Duration REGISTRATION_TTL = Duration.ofMinutes(30);
  private static final int TOKEN_BYTES = 32;
  private static final int EMAIL_VERIFICATION_TTL_HOURS = 24;
  private static final int PASSWORD_RESET_TTL_HOURS = 1;

  private final UserAuthTokenRepository userAuthTokenRepository;
  private final Clock clock;
  private final SecureRandom secureRandom = new SecureRandom();

  public AuthTokenService(UserAuthTokenRepository userAuthTokenRepository, Clock clock) {
    this.userAuthTokenRepository = userAuthTokenRepository;
    this.clock = clock;
  }

  void saveRegistration(UUID userId, UUID mailId, String proof, String passwordHash) {
    userAuthTokenRepository.saveRegistration(
        userId,
        mailId,
        RefreshTokenCodec.hash(proof),
        passwordHash,
        OffsetDateTime.now(clock).plus(REGISTRATION_TTL));
  }

  void attachResend(UUID userId, UUID mailId, String proof) {
    if (RefreshTokenCodec.isValidShape(proof))
      userAuthTokenRepository.attachResend(
          userId, mailId, RefreshTokenCodec.hash(proof), OffsetDateTime.now(clock));
  }

  Optional<String> pendingPassword(UUID userId, String token, String proof, OffsetDateTime now) {
    if (!RefreshTokenCodec.isValidShape(proof)) return Optional.empty();
    return userAuthTokenRepository.pendingPassword(
        userId, hashToken(token), RefreshTokenCodec.hash(proof), now);
  }

  public String createEmailVerificationToken(UUID userId) {
    String token = generateToken();
    activateToken(
        userId, AuthTokenPurpose.EMAIL_VERIFICATION, token, OffsetDateTime.now(clock), null);
    return token;
  }

  public String createPasswordResetToken(UUID userId) {
    String token = generateToken();
    activateToken(userId, AuthTokenPurpose.PASSWORD_RESET, token, OffsetDateTime.now(clock), null);
    return token;
  }

  /** Only called under the user lock after confirmed SMTP acceptance (or by test fixtures). */
  void activateToken(
      UUID userId, AuthTokenPurpose purpose, String token, OffsetDateTime now, UUID mailId) {
    int ttlHours = EMAIL_VERIFICATION_TTL_HOURS;
    if (purpose == AuthTokenPurpose.PASSWORD_RESET) {
      userAuthTokenRepository.consumeActiveTokensForUser(purpose, userId, now);
      ttlHours = PASSWORD_RESET_TTL_HOURS;
    }
    String hash = hashToken(token);
    userAuthTokenRepository.create(userId, purpose, hash, now.plusHours(ttlHours), now);
    if (purpose == AuthTokenPurpose.EMAIL_VERIFICATION && mailId != null)
      userAuthTokenRepository.bindVerification(userId, mailId, hash);
  }

  public void consumeToken(
      UUID userId, String token, AuthTokenPurpose purpose, OffsetDateTime now) {
    if (!userAuthTokenRepository.consumeActiveToken(userId, purpose, hashToken(token), now))
      throw new InvalidAuthTokenException();
  }

  public void consumeActivePasswordResetTokens(UUID userId) {
    userAuthTokenRepository.consumeActiveTokensForUser(
        AuthTokenPurpose.PASSWORD_RESET, userId, OffsetDateTime.now(clock));
  }

  public UUID findUser(String token, AuthTokenPurpose purpose) {
    if (!RefreshTokenCodec.isValidShape(token)) throw new InvalidAuthTokenException();
    return userAuthTokenRepository
        .findActiveUser(purpose, hashToken(token), OffsetDateTime.now(clock))
        .orElseThrow(InvalidAuthTokenException::new);
  }

  public void consumeAllForUser(UUID userId) {
    userAuthTokenRepository.consumeAllForUser(userId, OffsetDateTime.now(clock));
  }

  String generateToken() {
    byte[] bytes = new byte[TOKEN_BYTES];
    secureRandom.nextBytes(bytes);
    return Base64.getUrlEncoder().withoutPadding().encodeToString(bytes);
  }

  private static String hashToken(String token) {
    try {
      MessageDigest digest = MessageDigest.getInstance("SHA-256");
      byte[] hash = digest.digest(token.getBytes(StandardCharsets.UTF_8));
      return HexFormat.of().formatHex(hash);
    } catch (NoSuchAlgorithmException exception) {
      throw new IllegalStateException("SHA-256 is not available", exception);
    }
  }
}
