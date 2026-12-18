package com.offertrack.ratelimit;

import java.time.Duration;
import java.util.List;
import org.jooq.DSLContext;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Component;
import org.springframework.transaction.PlatformTransactionManager;
import org.springframework.transaction.TransactionDefinition;
import org.springframework.transaction.support.TransactionTemplate;

/** Reserves both limits in the caller's short preparation transaction. */
@Component
public class AuthMailBudget {
  private final DSLContext dsl;
  private final RateLimiter limiter;
  private final TransactionTemplate reservation;
  private final RateLimitProperties.Policy global;
  private final RateLimitProperties.Policy links;
  private final RateLimitProperties.Policy notices;

  public AuthMailBudget(
      DSLContext dsl,
      RateLimiter limiter,
      PlatformTransactionManager manager,
      @Value("${app.mail.global-attempts:60}") int globalAttempts,
      @Value("${app.mail.link-attempts:6}") int linkAttempts,
      @Value("${app.mail.notice-attempts:6}") int noticeAttempts) {
    this.dsl = dsl.configuration().deriveSettings(s -> s.withExecuteLogging(false)).dsl();
    this.limiter = limiter;
    reservation = new TransactionTemplate(manager);
    reservation.setPropagationBehavior(TransactionDefinition.PROPAGATION_NESTED);
    global = policy(globalAttempts, 10000);
    links = policy(linkAttempts, 100);
    notices = policy(noticeAttempts, 100);
  }

  private static RateLimitProperties.Policy policy(int limit, int maximum) {
    if (limit < 1 || limit > maximum)
      throw new IllegalArgumentException("Invalid auth mail budget");
    return new RateLimitProperties.Policy(limit, Duration.ofMinutes(10));
  }

  /** Zero means reserved; otherwise the retry delay. A denied reservation writes no counters. */
  public long reserve(String email, boolean notice) {
    // All senders use the same transaction-scoped lock before sampling the bucket.
    dsl.fetch("select pg_advisory_xact_lock(?)", 712305592656401215L);
    return reservation.execute(
        status -> {
          long delay = 0;
          for (RateLimitAttempt attempt :
              List.of(
                  new RateLimitAttempt(
                      RateLimitPolicy.AUTH_MAIL_GLOBAL,
                      RateLimitSubjectType.GLOBAL,
                      "auth-mail-global",
                      global),
                  new RateLimitAttempt(
                      notice ? RateLimitPolicy.AUTH_MAIL_NOTICE : RateLimitPolicy.AUTH_MAIL_LINK,
                      RateLimitSubjectType.EMAIL,
                      "auth-mail:" + email,
                      notice ? notices : links))) {
            var decision = limiter.consume(attempt);
            if (!decision.allowed()) delay = Math.max(delay, decision.retryAfterSeconds());
          }
          if (delay != 0) status.setRollbackOnly();
          return delay;
        });
  }
}
