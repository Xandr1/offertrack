package com.offertrack.auth;

import static com.offertrack.jooq.generated.tables.PendingRegistrations.PENDING_REGISTRATIONS;
import static com.offertrack.jooq.generated.tables.UserAuthTokens.USER_AUTH_TOKENS;

import java.time.OffsetDateTime;
import java.util.Optional;
import java.util.UUID;
import org.jooq.Condition;
import org.jooq.DSLContext;
import org.springframework.stereotype.Repository;

@Repository
public class UserAuthTokenRepository {
  private final DSLContext dsl;

  public UserAuthTokenRepository(DSLContext dsl) {
    this.dsl = dsl.configuration().deriveSettings(s -> s.withExecuteLogging(false)).dsl();
  }

  // The user lock serializes registration, SMTP activation, completion and Google claims.
  void saveRegistration(
      UUID userId, UUID mailId, byte[] proofHash, String passwordHash, OffsetDateTime expiresAt) {
    dsl.deleteFrom(PENDING_REGISTRATIONS).where(PENDING_REGISTRATIONS.USER_ID.eq(userId)).execute();
    dsl.insertInto(PENDING_REGISTRATIONS)
        .set(PENDING_REGISTRATIONS.USER_ID, userId)
        .set(PENDING_REGISTRATIONS.MAIL_ID, mailId)
        .set(PENDING_REGISTRATIONS.PROOF_HASH, proofHash)
        .set(PENDING_REGISTRATIONS.PASSWORD_HASH, passwordHash)
        .set(PENDING_REGISTRATIONS.EXPIRES_AT, expiresAt)
        .execute();
  }

  private static Condition matchingRegistration(UUID userId, byte[] proofHash, OffsetDateTime now) {
    return PENDING_REGISTRATIONS
        .USER_ID
        .eq(userId)
        .and(PENDING_REGISTRATIONS.PROOF_HASH.eq(proofHash))
        .and(PENDING_REGISTRATIONS.EXPIRES_AT.gt(now));
  }

  // Keep the current link and deadline. Only SMTP activation can switch the token binding.
  void attachResend(UUID userId, UUID mailId, byte[] proofHash, OffsetDateTime now) {
    dsl.update(PENDING_REGISTRATIONS)
        .set(PENDING_REGISTRATIONS.MAIL_ID, mailId)
        .where(matchingRegistration(userId, proofHash, now))
        .execute();
  }

  void bindVerification(UUID userId, UUID mailId, String tokenHash) {
    dsl.update(PENDING_REGISTRATIONS)
        .set(PENDING_REGISTRATIONS.VERIFICATION_TOKEN_HASH, tokenHash)
        .where(PENDING_REGISTRATIONS.USER_ID.eq(userId))
        .and(PENDING_REGISTRATIONS.MAIL_ID.eq(mailId))
        .execute();
  }

  Optional<String> pendingPassword(
      UUID userId, String tokenHash, byte[] proofHash, OffsetDateTime now) {
    return dsl.select(PENDING_REGISTRATIONS.PASSWORD_HASH)
        .from(PENDING_REGISTRATIONS)
        .where(matchingRegistration(userId, proofHash, now))
        .and(PENDING_REGISTRATIONS.VERIFICATION_TOKEN_HASH.eq(tokenHash))
        .fetchOptional(PENDING_REGISTRATIONS.PASSWORD_HASH);
  }

  public void create(
      UUID userId,
      AuthTokenPurpose purpose,
      String tokenHash,
      OffsetDateTime expiresAt,
      OffsetDateTime createdAt) {
    int inserted =
        dsl.insertInto(USER_AUTH_TOKENS)
            .set(USER_AUTH_TOKENS.ID, UUID.randomUUID())
            .set(USER_AUTH_TOKENS.USER_ID, userId)
            .set(USER_AUTH_TOKENS.PURPOSE, purpose.value())
            .set(USER_AUTH_TOKENS.TOKEN_HASH, tokenHash)
            .set(USER_AUTH_TOKENS.EXPIRES_AT, expiresAt)
            .set(USER_AUTH_TOKENS.CREATED_AT, createdAt)
            .onConflictDoNothing()
            .execute();
    if (inserted != 1) throw new AuthServiceUnavailableException();
  }

  public boolean consumeActiveToken(
      UUID userId, AuthTokenPurpose purpose, String tokenHash, OffsetDateTime consumedAt) {
    return dsl.update(USER_AUTH_TOKENS)
            .set(USER_AUTH_TOKENS.CONSUMED_AT, consumedAt)
            .where(USER_AUTH_TOKENS.USER_ID.eq(userId))
            .and(USER_AUTH_TOKENS.PURPOSE.eq(purpose.value()))
            .and(USER_AUTH_TOKENS.TOKEN_HASH.eq(tokenHash))
            .and(USER_AUTH_TOKENS.CONSUMED_AT.isNull())
            .and(USER_AUTH_TOKENS.EXPIRES_AT.gt(consumedAt))
            .execute()
        == 1;
  }

  public Optional<UUID> findActiveUser(AuthTokenPurpose purpose, String hash, OffsetDateTime now) {
    return dsl.select(USER_AUTH_TOKENS.USER_ID)
        .from(USER_AUTH_TOKENS)
        .where(USER_AUTH_TOKENS.PURPOSE.eq(purpose.value()))
        .and(USER_AUTH_TOKENS.TOKEN_HASH.eq(hash))
        .and(USER_AUTH_TOKENS.CONSUMED_AT.isNull())
        .and(USER_AUTH_TOKENS.EXPIRES_AT.gt(now))
        .fetchOptional(USER_AUTH_TOKENS.USER_ID);
  }

  public void consumeAllForUser(UUID userId, OffsetDateTime now) {
    dsl.deleteFrom(PENDING_REGISTRATIONS).where(PENDING_REGISTRATIONS.USER_ID.eq(userId)).execute();
    dsl.update(USER_AUTH_TOKENS)
        .set(USER_AUTH_TOKENS.CONSUMED_AT, now)
        .where(USER_AUTH_TOKENS.USER_ID.eq(userId))
        .and(USER_AUTH_TOKENS.CONSUMED_AT.isNull())
        .execute();
  }

  public int consumeActiveTokensForUser(
      AuthTokenPurpose purpose, UUID userId, OffsetDateTime consumedAt) {
    return dsl.update(USER_AUTH_TOKENS)
        .set(USER_AUTH_TOKENS.CONSUMED_AT, consumedAt)
        .where(USER_AUTH_TOKENS.PURPOSE.eq(purpose.value()))
        .and(USER_AUTH_TOKENS.USER_ID.eq(userId))
        .and(USER_AUTH_TOKENS.CONSUMED_AT.isNull())
        .and(USER_AUTH_TOKENS.EXPIRES_AT.gt(consumedAt))
        .execute();
  }
}
