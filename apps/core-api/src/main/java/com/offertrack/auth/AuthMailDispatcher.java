package com.offertrack.auth;

import com.offertrack.jooq.generated.tables.records.AuthMailOutboxRecord;
import com.offertrack.ratelimit.AuthMailBudget;
import com.offertrack.users.User;
import com.offertrack.users.UserRepository;
import java.time.Clock;
import java.time.OffsetDateTime;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.mail.MailAuthenticationException;
import org.springframework.mail.MailException;
import org.springframework.stereotype.Component;
import org.springframework.transaction.PlatformTransactionManager;
import org.springframework.transaction.TransactionDefinition;
import org.springframework.transaction.support.TransactionTemplate;

@Component
public class AuthMailDispatcher {
  private static final Logger log = LoggerFactory.getLogger(AuthMailDispatcher.class);
  private final AuthMailOutbox outbox;
  private final UserRepository users;
  private final UserIdentityRepository identities;
  private final AuthTokenService tokens;
  private final AuthEmailService email;
  private final AuthMailBudget budget;
  private final Clock clock;
  private final TransactionTemplate transaction;

  public AuthMailDispatcher(
      AuthMailOutbox outbox,
      UserRepository users,
      UserIdentityRepository identities,
      AuthTokenService tokens,
      AuthEmailService email,
      AuthMailBudget budget,
      Clock clock,
      PlatformTransactionManager manager) {
    this.outbox = outbox;
    this.users = users;
    this.identities = identities;
    this.tokens = tokens;
    this.email = email;
    this.budget = budget;
    this.clock = clock;
    transaction = new TransactionTemplate(manager);
    transaction.setPropagationBehavior(TransactionDefinition.PROPAGATION_REQUIRES_NEW);
    transaction.setTimeout(10);
  }

  /** Each invocation claims at most one committed intent. SMTP runs outside all transactions. */
  public boolean dispatchOne() {
    if (org.springframework.transaction.support.TransactionSynchronizationManager
        .isActualTransactionActive())
      throw new IllegalStateException("Auth mail delivery requires an independent worker");
    var claim = transaction.execute(status -> outbox.claim());
    if (claim == null) return false;
    Prepared prepared = transaction.execute(status -> prepare(claim));
    if (prepared == null) return true;
    try {
      switch (prepared.purpose()) {
        case EMAIL_VERIFICATION -> email.sendVerificationEmail(prepared.user(), prepared.token());
        case PASSWORD_RESET -> email.sendPasswordResetEmail(prepared.user(), prepared.token());
        case PASSWORD_CHANGED -> email.sendPasswordChangedEmail(prepared.user());
      }
    } catch (MailException failure) {
      boolean permanent = isPermanent(failure);
      transaction.executeWithoutResult(status -> retry(claim, permanent));
      log.warn(
          "auth_mail_delivery_failed category={}",
          permanent ? "permanent" : "transient_or_unknown");
      return true;
    }

    // If commit fails or its acknowledgement is lost, the next worker reads durable state.
    // The existing link stays valid unless this complete transaction committed.
    if (Boolean.TRUE.equals(transaction.execute(status -> activate(claim, prepared)))) {
      log.info("auth_mail_delivery_accepted purpose={}", prepared.purpose());
    }
    return true;
  }

  public void cleanup() {
    transaction.executeWithoutResult(
        status -> {
          outbox.cleanup();
          outbox.reportBacklog();
        });
  }

  private Prepared prepare(AuthMailOutboxRecord claim) {
    User user = users.lockById(claim.getUserId()).orElse(null);
    var current = outbox.lockAttempt(claim);
    if (current == null) return null;
    OffsetDateTime now = OffsetDateTime.now(clock);
    if (!current.getLeaseUntil().isAfter(now)) return null;
    AuthMailPurpose purpose = AuthMailPurpose.valueOf(current.getPurpose());
    if (!eligible(current, user, purpose, now)) {
      outbox.cancel(current, "obsolete_or_expired", now);
      return null;
    }
    if (current.getAttempts() >= AuthMailOutbox.MAX_ATTEMPTS) {
      outbox.fail(current, "attempts_exhausted", now);
      return null;
    }
    long delay = budget.reserve(user.email(), purpose == AuthMailPurpose.PASSWORD_CHANGED);
    now = OffsetDateTime.now(clock);
    if (!current.getLeaseUntil().isAfter(now)) return null;
    if (!eligible(current, user, purpose, now)) {
      outbox.cancel(current, "obsolete_or_expired", now);
      return null;
    }
    if (delay > 0) {
      outbox.defer(current, now.plusSeconds(delay), "budget", now);
      return null;
    }
    outbox.countAttempt(current);
    return new Prepared(
        user, purpose, purpose.tokenPurpose() == null ? null : tokens.generateToken());
  }

  private boolean activate(AuthMailOutboxRecord claim, Prepared prepared) {
    User user = users.lockById(claim.getUserId()).orElse(null);
    var current = outbox.lockAttempt(claim);
    if (current == null) return false;
    OffsetDateTime now = OffsetDateTime.now(clock);
    if (!current.getLeaseUntil().isAfter(now)) return false;
    if (!eligible(current, user, prepared.purpose(), now)) {
      outbox.cancel(current, "obsolete_or_expired", now);
      return false;
    }
    if (prepared.purpose().tokenPurpose() != null) {
      tokens.activateToken(
          user.id(), prepared.purpose().tokenPurpose(), prepared.token(), now, current.getId());
    }
    outbox.complete(current, now);
    return true;
  }

  private void retry(AuthMailOutboxRecord claim, boolean permanent) {
    users.lockById(claim.getUserId());
    var current = outbox.lockAttempt(claim);
    if (current == null) return;
    OffsetDateTime now = OffsetDateTime.now(clock);
    if (!current.getLeaseUntil().isAfter(now)) return;
    if (permanent) {
      outbox.fail(current, "permanent", now);
    } else {
      long backoff = 30L << Math.min(current.getAttempts(), 5);
      outbox.defer(current, now.plusSeconds(backoff), "transient_or_unknown", now);
    }
  }

  private boolean eligible(
      AuthMailOutboxRecord current, User user, AuthMailPurpose purpose, OffsetDateTime now) {
    if (user == null
        || !current.getExpiresAt().isAfter(now)
        || !current.getAddressBinding().equals(outbox.binding(user, purpose))) return false;
    return switch (purpose) {
      case EMAIL_VERIFICATION ->
          user.emailVerifiedAt() == null && !identities.hasGoogleIdentity(user.id());
      case PASSWORD_RESET -> user.emailVerifiedAt() != null && user.passwordHash() != null;
      case PASSWORD_CHANGED -> user.emailVerifiedAt() != null;
    };
  }

  static boolean isPermanent(MailException failure) {
    if (failure instanceof MailAuthenticationException authentication) {
      // Angus exposes an AUTH rejection as an AuthenticationFailedException without a
      // structured reply code. Only an explicit permanent SMTP reply is definitive.
      return authentication.getCause()
              instanceof jakarta.mail.AuthenticationFailedException rejected
          && rejected.getMessage() != null
          && rejected.getMessage().matches("(?s)^5[0-9]{2}(?:[ -].*|$)");
    }
    // JavaMail reports a positive DATA completion only by returning successfully.
    // A definitive SMTP 5xx rejection is permanent; disconnects and timeouts are unknown.
    if (failure instanceof org.springframework.mail.MailSendException send) {
      for (Exception messageFailure : send.getMessageExceptions()) {
        Throwable current = messageFailure;
        for (int depth = 0; current != null && depth < 10; depth++) {
          if (current instanceof org.eclipse.angus.mail.smtp.SMTPAddressFailedException rejected)
            return rejected.getReturnCode() >= 500 && rejected.getReturnCode() < 600;
          if (current instanceof org.eclipse.angus.mail.smtp.SMTPSendFailedException rejected)
            return rejected.getReturnCode() >= 500 && rejected.getReturnCode() < 600;
          current =
              current instanceof jakarta.mail.MessagingException messaging
                  ? messaging.getNextException()
                  : current.getCause();
        }
      }
    }
    return false;
  }

  private record Prepared(User user, AuthMailPurpose purpose, String token) {
    @Override
    public String toString() {
      return "Prepared[redacted]";
    }
  }
}
