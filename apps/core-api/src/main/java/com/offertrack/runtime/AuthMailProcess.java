package com.offertrack.runtime;

import com.offertrack.auth.AuthEmailService;
import com.offertrack.auth.AuthMailDispatcher;
import com.offertrack.auth.AuthMailOutbox;
import com.offertrack.auth.AuthTokenCleanup;
import com.offertrack.auth.AuthTokenService;
import com.offertrack.auth.UserAuthTokenRepository;
import com.offertrack.auth.UserIdentityRepository;
import com.offertrack.config.TimeConfig;
import com.offertrack.config.WebProperties;
import com.offertrack.ratelimit.AuthMailBudget;
import com.offertrack.ratelimit.PostgresRateLimiter;
import com.offertrack.ratelimit.RateLimitProperties;
import com.offertrack.ratelimit.RateLimitSubjectHasher;
import com.offertrack.users.UserRepository;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.boot.WebApplicationType;
import org.springframework.boot.autoconfigure.ImportAutoConfiguration;
import org.springframework.boot.builder.SpringApplicationBuilder;
import org.springframework.boot.context.properties.EnableConfigurationProperties;
import org.springframework.boot.jdbc.autoconfigure.DataSourceAutoConfiguration;
import org.springframework.boot.jdbc.autoconfigure.DataSourceTransactionManagerAutoConfiguration;
import org.springframework.boot.jooq.autoconfigure.JooqAutoConfiguration;
import org.springframework.boot.mail.autoconfigure.MailSenderAutoConfiguration;
import org.springframework.boot.transaction.autoconfigure.TransactionAutoConfiguration;
import org.springframework.context.annotation.Import;

/** Explicitly assembled one-shot context. No component scan, Flyway, or HTTP server. */
@ImportAutoConfiguration({
  DataSourceAutoConfiguration.class,
  DataSourceTransactionManagerAutoConfiguration.class,
  JooqAutoConfiguration.class,
  MailSenderAutoConfiguration.class,
  TransactionAutoConfiguration.class
})
@EnableConfigurationProperties({RateLimitProperties.class, WebProperties.class})
@Import({
  TimeConfig.class, UserRepository.class, UserIdentityRepository.class,
      UserAuthTokenRepository.class,
  AuthTokenService.class, AuthTokenCleanup.class, AuthMailOutbox.class, AuthEmailService.class,
  AuthMailDispatcher.class, AuthMailBudget.class, PostgresRateLimiter.class,
      RateLimitSubjectHasher.class
})
public class AuthMailProcess {
  private static final Logger log = LoggerFactory.getLogger(AuthMailProcess.class);

  static int run(String[] arguments) {
    // Includes startup, database access and SMTP. The process exits before any claimed lease
    // can be taken over, even if a transport or resolver fails to respect socket timeouts.
    var executor = Executors.newSingleThreadExecutor(Thread.ofVirtual().factory());
    var task = executor.submit(() -> execute(arguments));
    try {
      return task.get(90, TimeUnit.SECONDS);
    } catch (TimeoutException exception) {
      log.error("auth_mail_worker_failed category=deadline");
      return 1;
    } catch (ExecutionException exception) {
      log.error("auth_mail_worker_failed category=startup_or_store");
      return 1;
    } catch (InterruptedException exception) {
      Thread.currentThread().interrupt();
      return 1;
    } finally {
      task.cancel(true);
      executor.shutdownNow();
    }
  }

  private static int execute(String[] arguments) {
    long deadline = System.nanoTime() + TimeUnit.SECONDS.toNanos(60);
    try (var context =
        new SpringApplicationBuilder(AuthMailProcess.class)
            .web(WebApplicationType.NONE)
            .registerShutdownHook(false)
            .run(arguments)) {
      var dispatcher = context.getBean(AuthMailDispatcher.class);
      int taken = 0;
      while (taken < 20 && System.nanoTime() < deadline && dispatcher.dispatchOne()) taken++;
      dispatcher.cleanup();
      context.getBean(AuthTokenCleanup.class).afterAuthOperation();
      log.info("auth_mail_worker_completed processed={}", taken);
      return 0;
    }
  }
}
