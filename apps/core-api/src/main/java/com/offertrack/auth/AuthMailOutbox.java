package com.offertrack.auth;

import static com.offertrack.jooq.generated.tables.AuthMailOutbox.AUTH_MAIL_OUTBOX;

import com.offertrack.jooq.generated.tables.records.AuthMailOutboxRecord;
import com.offertrack.ratelimit.RateLimitSubjectHasher;
import com.offertrack.users.User;
import java.time.Clock;
import java.time.OffsetDateTime;
import java.util.UUID;
import org.jooq.Condition;
import org.jooq.DSLContext;
import org.springframework.stereotype.Repository;

@Repository
public class AuthMailOutbox {
  static final int MAX_ATTEMPTS = 5;
  static final int LEASE_SECONDS = 120;
  private final DSLContext dsl;
  private final RateLimitSubjectHasher hasher;
  private final Clock clock;

  public AuthMailOutbox(DSLContext dsl, RateLimitSubjectHasher hasher, Clock clock) {
    this.dsl = dsl.configuration().deriveSettings(s -> s.withExecuteLogging(false)).dsl();
    this.hasher = hasher;
    this.clock = clock;
  }

  /** Caller holds the user lock. Only a new intent returns an ID, never a coalesced one. */
  public UUID enqueue(User user, AuthMailPurpose purpose) {
    Condition work =
        active()
            .and(AUTH_MAIL_OUTBOX.USER_ID.eq(user.id()))
            .and(AUTH_MAIL_OUTBOX.PURPOSE.eq(purpose.name()));
    var existing =
        purpose == AuthMailPurpose.PASSWORD_CHANGED
            ? null
            : dsl.selectFrom(AUTH_MAIL_OUTBOX).where(work).forUpdate().fetchOne();
    OffsetDateTime now = OffsetDateTime.now(clock);
    String binding = binding(user, purpose);
    if (existing != null) {
      if (existing.getExpiresAt().isAfter(now) && binding.equals(existing.getAddressBinding()))
        return null;
      finish(work, "CANCELLED", "obsolete_or_expired", now);
    }
    UUID id = UUID.randomUUID();
    dsl.insertInto(AUTH_MAIL_OUTBOX)
        .set(AUTH_MAIL_OUTBOX.ID, id)
        .set(AUTH_MAIL_OUTBOX.USER_ID, user.id())
        .set(AUTH_MAIL_OUTBOX.PURPOSE, purpose.name())
        .set(AUTH_MAIL_OUTBOX.ADDRESS_BINDING, binding)
        .set(AUTH_MAIL_OUTBOX.CREATED_AT, now)
        .set(AUTH_MAIL_OUTBOX.EXPIRES_AT, now.plus(purpose.lifetime()))
        .set(AUTH_MAIL_OUTBOX.DUE_AT, now)
        .set(AUTH_MAIL_OUTBOX.STATE, "PENDING")
        .execute();
    return id;
  }

  public void cancelLinks(UUID userId) {
    finish(
        active()
            .and(AUTH_MAIL_OUTBOX.USER_ID.eq(userId))
            .and(AUTH_MAIL_OUTBOX.PURPOSE.ne(AuthMailPurpose.PASSWORD_CHANGED.name())),
        "CANCELLED",
        "obsolete",
        OffsetDateTime.now(clock));
  }

  String binding(User user, AuthMailPurpose purpose) {
    return hasher.hash("auth-mail-address:" + purpose.name() + ":" + user.email());
  }

  AuthMailOutboxRecord claim() {
    OffsetDateTime now = OffsetDateTime.now(clock);
    var earlier = AUTH_MAIL_OUTBOX.as("earlier");
    var row =
        dsl.selectFrom(AUTH_MAIL_OUTBOX)
            .where(
                AUTH_MAIL_OUTBOX
                    .STATE
                    .eq("PENDING")
                    .and(AUTH_MAIL_OUTBOX.DUE_AT.le(now))
                    .or(
                        AUTH_MAIL_OUTBOX
                            .STATE
                            .eq("CLAIMED")
                            .and(AUTH_MAIL_OUTBOX.LEASE_UNTIL.le(now))))
            // Only the first outstanding event of a user and purpose may be claimed.
            .andNotExists(
                dsl.selectOne()
                    .from(earlier)
                    .where(earlier.USER_ID.eq(AUTH_MAIL_OUTBOX.USER_ID))
                    .and(earlier.PURPOSE.eq(AUTH_MAIL_OUTBOX.PURPOSE))
                    .and(earlier.STATE.in("PENDING", "CLAIMED"))
                    .and(earlier.ENQUEUE_ORDER.lt(AUTH_MAIL_OUTBOX.ENQUEUE_ORDER)))
            .orderBy(AUTH_MAIL_OUTBOX.DUE_AT, AUTH_MAIL_OUTBOX.ENQUEUE_ORDER)
            .limit(1)
            .forUpdate()
            .skipLocked()
            .fetchOne();
    if (row == null) return null;
    now = OffsetDateTime.now(clock);
    UUID attempt = UUID.randomUUID();
    return dsl.update(AUTH_MAIL_OUTBOX)
        .set(AUTH_MAIL_OUTBOX.STATE, "CLAIMED")
        .set(AUTH_MAIL_OUTBOX.ATTEMPT_ID, attempt)
        .set(AUTH_MAIL_OUTBOX.LEASE_UNTIL, now.plusSeconds(LEASE_SECONDS))
        .where(AUTH_MAIL_OUTBOX.ID.eq(row.getId()))
        .returning()
        .fetchOne();
  }

  AuthMailOutboxRecord lockAttempt(AuthMailOutboxRecord claim) {
    return dsl.selectFrom(AUTH_MAIL_OUTBOX).where(attempt(claim)).forUpdate().fetchOne();
  }

  void countAttempt(AuthMailOutboxRecord claim) {
    dsl.update(AUTH_MAIL_OUTBOX)
        .set(AUTH_MAIL_OUTBOX.ATTEMPTS, AUTH_MAIL_OUTBOX.ATTEMPTS.plus(1))
        .where(attempt(claim))
        .execute();
  }

  void complete(AuthMailOutboxRecord claim, OffsetDateTime now) {
    finish(attempt(claim), "COMPLETE", "accepted", now);
  }

  void cancel(AuthMailOutboxRecord claim, String outcome, OffsetDateTime now) {
    finish(attempt(claim), "CANCELLED", outcome, now);
  }

  void defer(AuthMailOutboxRecord claim, OffsetDateTime due, String outcome, OffsetDateTime now) {
    if (!due.isBefore(claim.getExpiresAt()) || claim.getAttempts() >= MAX_ATTEMPTS) {
      finish(attempt(claim), "FAILED", outcome, now);
      return;
    }
    dsl.update(AUTH_MAIL_OUTBOX)
        .set(AUTH_MAIL_OUTBOX.STATE, "PENDING")
        .setNull(AUTH_MAIL_OUTBOX.ATTEMPT_ID)
        .setNull(AUTH_MAIL_OUTBOX.LEASE_UNTIL)
        .set(AUTH_MAIL_OUTBOX.DUE_AT, due)
        .set(AUTH_MAIL_OUTBOX.OUTCOME, outcome)
        .where(attempt(claim))
        .execute();
  }

  void fail(AuthMailOutboxRecord claim, String outcome, OffsetDateTime now) {
    finish(attempt(claim), "FAILED", outcome, now);
  }

  void cleanup() {
    OffsetDateTime now = OffsetDateTime.now(clock);
    dsl.deleteFrom(AUTH_MAIL_OUTBOX)
        .where(
            AUTH_MAIL_OUTBOX.ID.in(
                dsl.select(AUTH_MAIL_OUTBOX.ID)
                    .from(AUTH_MAIL_OUTBOX)
                    .where(AUTH_MAIL_OUTBOX.FINISHED_AT.lt(now.minusDays(7)))
                    .orderBy(AUTH_MAIL_OUTBOX.FINISHED_AT)
                    .limit(100)
                    .forUpdate()
                    .skipLocked()))
        .execute();
  }

  void reportBacklog() {
    OffsetDateTime now = OffsetDateTime.now(clock);
    var counts =
        dsl.select(
                org.jooq.impl.DSL.count().filterWhere(active()),
                org.jooq.impl.DSL.min(AUTH_MAIL_OUTBOX.DUE_AT).filterWhere(active()),
                org.jooq.impl.DSL.count().filterWhere(AUTH_MAIL_OUTBOX.STATE.eq("FAILED")),
                org.jooq
                    .impl
                    .DSL
                    .count()
                    .filterWhere(
                        AUTH_MAIL_OUTBOX
                            .STATE
                            .eq("CLAIMED")
                            .and(AUTH_MAIL_OUTBOX.LEASE_UNTIL.le(now))))
            .from(AUTH_MAIL_OUTBOX)
            .fetchSingle();
    long oldestDueSeconds =
        counts.value2() == null
            ? 0
            : Math.max(0, java.time.Duration.between(counts.value2(), now).toSeconds());
    org.slf4j.LoggerFactory.getLogger(AuthMailOutbox.class)
        .info(
            "auth_mail_backlog pending={} oldest_due_seconds={} failed={} expired_leases={}",
            counts.value1(),
            oldestDueSeconds,
            counts.value3(),
            counts.value4());
  }

  private void finish(Condition condition, String state, String outcome, OffsetDateTime now) {
    dsl.update(AUTH_MAIL_OUTBOX)
        .set(AUTH_MAIL_OUTBOX.STATE, state)
        .set(AUTH_MAIL_OUTBOX.OUTCOME, outcome)
        .set(AUTH_MAIL_OUTBOX.FINISHED_AT, now)
        .setNull(AUTH_MAIL_OUTBOX.ATTEMPT_ID)
        .setNull(AUTH_MAIL_OUTBOX.LEASE_UNTIL)
        .where(condition)
        .execute();
  }

  private static Condition attempt(AuthMailOutboxRecord claim) {
    return AUTH_MAIL_OUTBOX
        .ID
        .eq(claim.getId())
        .and(AUTH_MAIL_OUTBOX.STATE.eq("CLAIMED"))
        .and(AUTH_MAIL_OUTBOX.ATTEMPT_ID.eq(claim.getAttemptId()));
  }

  private static Condition active() {
    return AUTH_MAIL_OUTBOX.STATE.in("PENDING", "CLAIMED");
  }
}
