package com.offertrack;

import static com.offertrack.jooq.generated.tables.AuthSessions.AUTH_SESSIONS;
import static com.offertrack.jooq.generated.tables.UserAuthTokens.USER_AUTH_TOKENS;
import static org.assertj.core.api.Assertions.*;
import static org.mockito.Mockito.doAnswer;
import static org.mockito.Mockito.verifyNoInteractions;
import static org.springframework.security.test.web.servlet.request.SecurityMockMvcRequestPostProcessors.csrf;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.*;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.*;

import com.offertrack.auth.*;
import com.offertrack.auth.dto.*;
import com.offertrack.ratelimit.RateLimitGuard;
import com.offertrack.users.User;
import com.offertrack.users.UserRepository;
import jakarta.servlet.http.Cookie;
import java.sql.SQLException;
import java.time.OffsetDateTime;
import java.util.List;
import java.util.UUID;
import java.util.concurrent.*;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.stream.IntStream;
import java.util.stream.Stream;
import org.jooq.DSLContext;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;
import org.mockito.stubbing.Answer;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.webmvc.test.autoconfigure.AutoConfigureMockMvc;
import org.springframework.boot.webmvc.test.autoconfigure.MockMvcPrint;
import org.springframework.context.annotation.Import;
import org.springframework.test.context.bean.override.mockito.MockitoBean;
import org.springframework.test.context.bean.override.mockito.MockitoSpyBean;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.request.MockHttpServletRequestBuilder;
import org.springframework.transaction.support.TransactionTemplate;
import org.springframework.web.server.ResponseStatusException;

@SpringBootTest(properties = "management.health.mail.enabled=false")
@AutoConfigureMockMvc(print = MockMvcPrint.NONE)
@Import(TestcontainersConfiguration.class)
class AuthSessionIntegrationTest {
  @Autowired AuthService auth;
  @Autowired GoogleOAuth2SuccessHandler googleHandler;
  @Autowired AuthSessionService sessions;
  @MockitoSpyBean UserRepository users;
  @Autowired AuthTokenService recovery;
  @Autowired UserIdentityRepository identities;
  @Autowired PasswordService passwords;
  @Autowired JwtService jwt;
  @Autowired AuthSessionCleanup cleanup;
  @Autowired DSLContext dsl;
  @Autowired MockMvc mvc;
  @Autowired org.springframework.transaction.PlatformTransactionManager transactionManager;
  @MockitoBean RateLimitGuard rateLimits;
  @MockitoBean AuthEmailService mail;

  @BeforeEach
  void clean() {
    dsl.execute("delete from application_interviews");
    dsl.execute("delete from job_applications");
    dsl.execute("delete from user_settings");
    dsl.execute("delete from user_auth_tokens");
    dsl.execute("delete from users");
  }

  private AuthService.AuthResult google(String subject, String email) {
    return auth.loginWithGoogle(new GoogleIdentity(subject, email, "User", true, "example.com"));
  }

  private User verifiedPasswordUser(String email) {
    var user = users.createUser(email, passwords.hash("Password1"), "User");
    users.markEmailVerified(user.id(), OffsetDateTime.now());
    return users.findById(user.id()).orElseThrow();
  }

  private UUID sessionId(SessionTokens tokens) {
    return jwt.verify(tokens.accessToken()).orElseThrow().sessionId();
  }

  private Cookie access(SessionTokens tokens) {
    return new Cookie("access_token", tokens.accessToken());
  }

  private Cookie refresh(SessionTokens tokens) {
    return new Cookie("refresh_token", tokens.refreshToken());
  }

  @Test
  void ownerClaimsAttackerRegistrationAndInvalidatesAllRecoveryTokens() throws Exception {
    var victim = users.createUser("victim@example.com", passwords.hash("Attacker1"), "Victim");
    String oldReset = recovery.createPasswordResetToken(victim.id());
    String oldVerification = recovery.createEmailVerificationToken(victim.id());
    var login = google("owner-subject", "victim@example.com");
    assertThat(login.response().user().id()).isEqualTo(victim.id());
    assertThat(users.findById(victim.id()).orElseThrow().passwordHash()).isNull();
    assertThat(users.findById(victim.id()).orElseThrow().emailVerifiedAt()).isNotNull();
    assertThatThrownBy(() -> auth.login(new LoginRequest("victim@example.com", "Attacker1")))
        .isInstanceOf(RuntimeException.class);
    assertThatThrownBy(
            () ->
                auth.resetPassword(
                    new ResetPasswordRequest(oldReset, "synthetic attacker replacement")))
        .isInstanceOf(InvalidAuthTokenException.class);
    assertThatThrownBy(
            () ->
                auth.verifyEmail(
                    new VerifyEmailRequest(oldVerification, "new synthetic passphrase one", null)))
        .isInstanceOf(InvalidAuthTokenException.class);
    assertThat(users.findById(victim.id()).orElseThrow().name()).isEqualTo("User");
    mvc.perform(get("/api/me").cookie(access(login.tokens()))).andExpect(status().isOk());
  }

  @Test
  void differentValidVerificationLinksHaveOneWinner() throws Exception {
    var pending = users.createUser("concurrent-verify@example.com", null, null);
    var first =
        new VerifyEmailRequest(
            recovery.createEmailVerificationToken(pending.id()),
            "new synthetic passphrase one",
            "First");
    var second =
        new VerifyEmailRequest(
            recovery.createEmailVerificationToken(pending.id()),
            "new synthetic passphrase two",
            "Second");
    var beforeUserLock = new CyclicBarrier(2);
    doAnswer(
            invocation -> {
              beforeUserLock.await(5, TimeUnit.SECONDS);
              return invocation.callRealMethod();
            })
        .when(users)
        .lockById(pending.id());
    try (var pool = Executors.newFixedThreadPool(2)) {
      var firstResult = pool.submit(() -> tryVerification(first));
      var secondResult = pool.submit(() -> tryVerification(second));
      boolean firstWon = firstResult.get(15, TimeUnit.SECONDS);
      assertThat(secondResult.get(15, TimeUnit.SECONDS)).isEqualTo(!firstWon);
      var winner = firstWon ? first : second;
      var loser = firstWon ? second : first;
      User completed = users.findById(pending.id()).orElseThrow();
      assertThat(completed.name()).isEqualTo(winner.name());
      assertThat(completed.emailVerifiedAt()).isNotNull();
      assertThat(passwords.matches(winner.newPassword(), completed.passwordHash())).isTrue();
      assertThat(passwords.matches(loser.newPassword(), completed.passwordHash())).isFalse();
      assertThat(unconsumedRecoveryLinks(pending.id())).isZero();
      assertThat(dsl.fetchCount(AUTH_SESSIONS, AUTH_SESSIONS.USER_ID.eq(pending.id()))).isZero();
    }
  }

  @ParameterizedTest
  @ValueSource(booleans = {false, true})
  void completionAndGoogleClaimFollowUserLockOrder(boolean verificationFirst) throws Exception {
    var pending =
        users.createUser(
            "google-race@example.com", passwords.hash("LegacyPassword1"), "Legacy name");
    var verification =
        new VerifyEmailRequest(
            recovery.createEmailVerificationToken(pending.id()),
            "new synthetic passphrase one",
            "Verified name");
    recovery.createPasswordResetToken(pending.id());
    Callable<Boolean> complete = () -> tryVerification(verification);
    Callable<AuthService.AuthResult> claim = () -> google("racing-owner", pending.email());
    Boolean completed;
    AuthService.AuthResult googleLogin;
    if (verificationFirst) {
      var results = raceInUserLockOrder(pending, complete, claim);
      completed = results.first();
      googleLogin = results.second();
    } else {
      var results = raceInUserLockOrder(pending, claim, complete);
      completed = results.second();
      googleLogin = results.first();
    }

    assertThat(completed).isEqualTo(verificationFirst);
    User after = users.findById(pending.id()).orElseThrow();
    assertThat(after.emailVerifiedAt()).isNotNull();
    assertThat(after.name()).isEqualTo(verificationFirst ? "Verified name" : "User");
    assertThat(unconsumedRecoveryLinks(pending.id())).isZero();
    mvc.perform(get("/api/me").cookie(access(googleLogin.tokens()))).andExpect(status().isOk());
    assertThat(identities.findGoogleUser("racing-owner")).contains(pending.id());
    assertLoginRejected(pending.email(), "LegacyPassword1");
    if (verificationFirst) {
      var localLogin = auth.login(new LoginRequest(pending.email(), verification.newPassword()));
      mvc.perform(get("/api/me").cookie(access(localLogin.tokens()))).andExpect(status().isOk());
    } else {
      assertThat(after.passwordHash()).isNull();
      assertLoginRejected(pending.email(), verification.newPassword());
    }
  }

  @ParameterizedTest
  @ValueSource(booleans = {false, true})
  void completionAndResendFollowUserLockOrder(boolean verificationFirst) throws Exception {
    var pending = users.createUser("resend-race@example.com", null, null);
    var verification =
        new VerifyEmailRequest(
            recovery.createEmailVerificationToken(pending.id()),
            "new synthetic passphrase one",
            null);
    Callable<Boolean> complete = () -> tryVerification(verification);
    Callable<GenericSuccessResponse> resend =
        () -> auth.resendVerificationEmail(new ResendVerificationRequest(pending.email()));
    if (verificationFirst) {
      var results = raceInUserLockOrder(pending, complete, resend);
      assertThat(results.first()).isTrue();
      assertThat(results.second().ok()).isTrue();
      verifyNoInteractions(mail);
    } else {
      var results = raceInUserLockOrder(pending, resend, complete);
      assertThat(results.first().ok()).isTrue();
      assertThat(results.second()).isTrue();
      verifyNoInteractions(mail);
      assertThat(
              dsl.fetchCount(
                  com.offertrack.jooq.generated.tables.AuthMailOutbox.AUTH_MAIL_OUTBOX,
                  com.offertrack.jooq.generated.tables.AuthMailOutbox.AUTH_MAIL_OUTBOX.USER_ID.eq(
                      pending.id()),
                  com.offertrack.jooq.generated.tables.AuthMailOutbox.AUTH_MAIL_OUTBOX.STATE.eq(
                      "CANCELLED")))
          .isEqualTo(1);
    }
    assertThat(unconsumedRecoveryLinks(pending.id())).isZero();
    var login = auth.login(new LoginRequest(pending.email(), verification.newPassword()));
    mvc.perform(get("/api/me").cookie(access(login.tokens()))).andExpect(status().isOk());
  }

  @ParameterizedTest
  @ValueSource(booleans = {false, true})
  void staleResetCannotTakeOverCompletionRegardlessOfLockOrder(boolean verificationFirst)
      throws Exception {
    var pending =
        users.createUser(
            "reset-race@example.com", passwords.hash("LegacyPassword1"), "Legacy name");
    var verification =
        new VerifyEmailRequest(
            recovery.createEmailVerificationToken(pending.id()),
            "new synthetic passphrase one",
            "New name");
    String staleToken = recovery.createPasswordResetToken(pending.id());
    Callable<Boolean> complete = () -> tryVerification(verification);
    Callable<Boolean> reset =
        () -> {
          try {
            auth.resetPassword(new ResetPasswordRequest(staleToken, "stale synthetic passphrase"));
            return true;
          } catch (InvalidAuthTokenException rejected) {
            return false;
          }
        };
    var results =
        verificationFirst
            ? raceInUserLockOrder(pending, complete, reset)
            : raceInUserLockOrder(pending, reset, complete);
    assertThat(results.first()).isEqualTo(verificationFirst);
    assertThat(results.second()).isEqualTo(!verificationFirst);
    assertThat(unconsumedRecoveryLinks(pending.id())).isZero();
    assertThat(users.findById(pending.id()).orElseThrow().name()).isEqualTo("New name");
    assertLoginRejected(pending.email(), "stale synthetic passphrase");
    var login = auth.login(new LoginRequest(pending.email(), verification.newPassword()));
    mvc.perform(get("/api/me").cookie(access(login.tokens()))).andExpect(status().isOk());
  }

  @Test
  void completionRejectsPendingRowsWithAnIdentityOrActiveSession() throws Exception {
    var withIdentity = users.createUser("identity@example.com", null, null);
    assertThat(identities.linkGoogle(withIdentity.id(), "linked", OffsetDateTime.now())).isTrue();
    var withSession = users.createUser("session@example.com", null, null);
    var session =
        new TransactionTemplate(transactionManager)
            .execute(
                status -> {
                  users.lockById(withSession.id()).orElseThrow();
                  return sessions.create(withSession.id());
                });

    for (User pending : List.of(withIdentity, withSession)) {
      String token = recovery.createEmailVerificationToken(pending.id());
      mvc.perform(verifyEmailRequest(token))
          .andExpect(status().isBadRequest())
          .andExpect(jsonPath("$.code").value("INVALID_AUTH_TOKEN"));
      assertThat(unconsumedRecoveryLinks(pending.id())).isEqualTo(1);
      assertThat(users.findById(pending.id()).orElseThrow().equals(pending)).isTrue();
    }
    assertThat(identities.findGoogleUser("linked")).contains(withIdentity.id());
    mvc.perform(get("/api/me").cookie(access(session))).andExpect(status().isOk());
  }

  @Test
  void deferredCommitFailureRollsBackCompletionAndAllTokenUpdates() throws Exception {
    var pending =
        users.createUser(
            "verify-rollback@example.com", passwords.hash("LegacyPassword1"), "Legacy name");
    String token = recovery.createEmailVerificationToken(pending.id());
    recovery.createEmailVerificationToken(pending.id());
    recovery.createPasswordResetToken(pending.id());
    dsl.execute(
        """
        create function auth_test_reject_completion() returns trigger language plpgsql as
        $$ begin raise sqlstate 'P0123' using message = 'synthetic completion rejection'; end $$
        """);
    dsl.execute(
        """
        create constraint trigger auth_test_reject_completion after update on users
        deferrable initially deferred for each row execute function auth_test_reject_completion()
        """);
    try {
      var result =
          mvc.perform(verifyEmailRequest(token))
              .andExpect(status().is5xxServerError())
              .andExpect(header().doesNotExist("Set-Cookie"))
              .andReturn();
      assertThat(result.getResolvedException()).hasRootCauseInstanceOf(SQLException.class);
      var cause =
          (SQLException)
              org.springframework.core.NestedExceptionUtils.getMostSpecificCause(
                  result.getResolvedException());
      assertThat(cause.getSQLState()).isEqualTo("P0123");
    } finally {
      dsl.execute("drop trigger auth_test_reject_completion on users");
      dsl.execute("drop function auth_test_reject_completion()");
    }
    assertThat(users.findById(pending.id()).orElseThrow().equals(pending)).isTrue();
    assertThat(unconsumedRecoveryLinks(pending.id())).isEqualTo(3);
    mvc.perform(verifyEmailRequest(token)).andExpect(status().isOk());
    assertThat(unconsumedRecoveryLinks(pending.id())).isZero();
  }

  private static MockHttpServletRequestBuilder verifyEmailRequest(String token) {
    return post("/auth/email/verify")
        .with(csrf())
        .contentType("application/json")
        .content("{\"token\":\"" + token + "\",\"newPassword\":\"new synthetic passphrase one\"}");
  }

  private int unconsumedRecoveryLinks(UUID userId) {
    return dsl.fetchCount(
        USER_AUTH_TOKENS,
        USER_AUTH_TOKENS.USER_ID.eq(userId),
        USER_AUTH_TOKENS.CONSUMED_AT.isNull());
  }

  private boolean tryVerification(VerifyEmailRequest request) {
    try {
      return auth.verifyEmail(request).verified();
    } catch (InvalidAuthTokenException rejected) {
      return false;
    }
  }

  private void assertLoginRejected(String email, String password) {
    assertThatThrownBy(() -> auth.login(new LoginRequest(email, password)))
        .isInstanceOfSatisfying(
            ResponseStatusException.class,
            rejection -> assertThat(rejection.getStatusCode().value()).isEqualTo(401));
  }

  private <T, U> LockOrderResults<T, U> raceInUserLockOrder(
      User user, Callable<T> firstOperation, Callable<U> secondOperation) throws Exception {
    var firstLock = new AtomicBoolean(true);
    var firstHasLock = new CountDownLatch(1);
    var secondAtLock = new CountDownLatch(1);
    Answer<Object> coordinate =
        invocation -> {
          if (firstLock.getAndSet(false)) {
            Object locked = invocation.callRealMethod();
            firstHasLock.countDown();
            assertThat(secondAtLock.await(5, TimeUnit.SECONDS)).isTrue();
            return locked;
          }
          secondAtLock.countDown();
          return invocation.callRealMethod();
        };
    doAnswer(coordinate).when(users).lockById(user.id());
    doAnswer(coordinate).when(users).lockByEmail(user.email());
    try (var pool = Executors.newFixedThreadPool(2)) {
      Future<T> first = pool.submit(firstOperation);
      assertThat(firstHasLock.await(5, TimeUnit.SECONDS)).isTrue();
      Future<U> second = pool.submit(secondOperation);
      return new LockOrderResults<>(
          first.get(15, TimeUnit.SECONDS), second.get(15, TimeUnit.SECONDS));
    }
  }

  private record LockOrderResults<T, U>(T first, U second) {}

  @Test
  void linkedSubjectNeverMovesWithChangedEmail() {
    var first = google("subject-a", "first@example.com");
    var other = google("subject-b", "other@example.com");
    var repeated = google("subject-a", "other@example.com");
    assertThat(repeated.response().user().id())
        .isEqualTo(first.response().user().id())
        .isNotEqualTo(other.response().user().id());
    assertThat(repeated.response().user().email()).isEqualTo("first@example.com");
    assertThat(
            auth.loginWithGoogle(new GoogleIdentity("subject-a", null, null, false, null))
                .response()
                .user()
                .id())
        .isEqualTo(first.response().user().id());
  }

  @Test
  void nonAuthoritativeFirstLinkCannotAffectVerifiedLocalAccount() {
    var user = verifiedPasswordUser("third-party@example.com");
    var login = auth.login(new LoginRequest(user.email(), "Password1"));
    String reset = recovery.createPasswordResetToken(user.id());
    assertThatThrownBy(
            () ->
                auth.loginWithGoogle(
                    new GoogleIdentity("unlinked-subject", user.email(), "New name", true, null)))
        .isInstanceOf(AuthenticationRequiredException.class);
    assertThat(users.findById(user.id()).orElseThrow().equals(user)).isTrue();
    assertThat(identities.hasGoogleIdentity(user.id())).isFalse();
    assertThat(dsl.fetchCount(AUTH_SESSIONS)).isEqualTo(1);
    assertThat(dsl.fetchCount(AUTH_SESSIONS, AUTH_SESSIONS.REVOKED_AT.isNotNull())).isZero();
    assertThat(recovery.findUser(reset, AuthTokenPurpose.PASSWORD_RESET)).isEqualTo(user.id());
    assertThat(sessions.refresh(login.tokens().refreshToken()).isPresent()).isTrue();
  }

  @Test
  void legacyOAuthUserIsLazilyLinkedAndVerifiedPasswordUserKeepsPassword() {
    var legacy =
        users
            .insertVerifiedOAuthUserIfAbsent("legacy@example.com", "Legacy", OffsetDateTime.now())
            .orElseThrow();
    assertThat(google("legacy-subject", legacy.email()).response().user().id())
        .isEqualTo(legacy.id());
    var existing = users.createUser("password@example.com", passwords.hash("Password1"), "User");
    users.markEmailVerified(existing.id(), OffsetDateTime.now());
    google("password-subject", existing.email());
    assertThat(auth.login(new LoginRequest(existing.email(), "Password1")).tokens().refreshToken())
        .isNotBlank();
    assertThatThrownBy(() -> google("another-subject", existing.email()))
        .isInstanceOf(AuthenticationRequiredException.class);
  }

  @Test
  void passwordAndGoogleCreateSessionsAndOrdinaryRequestsDoNotWriteActivity() throws Exception {
    var user = verifiedPasswordUser("owner@example.com");
    var first = google("subject", user.email());
    mvc.perform(get("/api/me").cookie(access(first.tokens()))).andExpect(status().isOk());
    var login = auth.login(new LoginRequest(user.email(), "Password1"));
    UUID id = sessionId(login.tokens());
    var before =
        dsl.fetchOne(
            "select last_refreshed_at, inactivity_expires_at from auth_sessions where id = ?", id);
    mvc.perform(get("/api/me").cookie(access(login.tokens()))).andExpect(status().isOk());
    mvc.perform(get("/api/me").header("Authorization", "Bearer " + login.accessToken()))
        .andExpect(status().isOk());
    assertThat(
            dsl.fetchOne(
                "select last_refreshed_at, inactivity_expires_at from auth_sessions where id = ?",
                id))
        .isEqualTo(before);
    assertThat(
            dsl.fetchOne(
                    "select octet_length(token_hash) from auth_refresh_tokens where session_id = ?",
                    id)
                .get(0, Integer.class))
        .isEqualTo(32);
  }

  @Test
  void refreshRotatesAndReplayCommitsWholeSessionRevocation() throws Exception {
    var initial = google("subject", "owner@example.com").tokens();
    var successor = sessions.refresh(initial.refreshToken()).orElseThrow();
    assertThat(successor.refreshToken()).isNotEqualTo(initial.refreshToken());
    mvc.perform(get("/api/me").cookie(access(successor))).andExpect(status().isOk());
    mvc.perform(post("/auth/refresh").with(csrf()).cookie(refresh(initial)))
        .andExpect(status().isUnauthorized())
        .andExpect(jsonPath("$.code").value("AUTHENTICATION_REQUIRED"));
    // A new request/connection observes the committed rejection, not a rolled-back mutation.
    mvc.perform(get("/api/me").cookie(access(successor))).andExpect(status().isUnauthorized());
    assertThat(sessions.refresh(successor.refreshToken())).isEmpty();
    assertThat(
            dsl.fetchOne(
                    "select revocation_reason from auth_sessions where id = ?", sessionId(initial))
                .get(0, String.class))
        .isEqualTo("refresh_replay");
  }

  @Test
  void concurrentRefreshHasOneSuccessAndRevokesSuccessor() throws Exception {
    var initial = google("subject", "owner@example.com").tokens();
    try (var pool = Executors.newFixedThreadPool(2)) {
      var start = new CountDownLatch(1);
      var tasks =
          IntStream.range(0, 2)
              .mapToObj(
                  i ->
                      pool.submit(
                          () -> {
                            start.await();
                            return sessions.refresh(initial.refreshToken());
                          }))
              .toList();
      start.countDown();
      var results =
          List.of(tasks.get(0).get(10, TimeUnit.SECONDS), tasks.get(1).get(10, TimeUnit.SECONDS));
      assertThat(results.stream().filter(java.util.Optional::isPresent).count()).isEqualTo(1);
      var winner = results.stream().flatMap(java.util.Optional::stream).findFirst().orElseThrow();
      assertThat(sessions.refresh(winner.refreshToken())).isEmpty();
      assertThat(sessions.authenticates(jwt.verify(winner.accessToken()).orElseThrow())).isFalse();
    }
  }

  @Test
  void expiredConsumedTokenStillDetectsReplayDuringActiveSession() {
    var initial = google("subject", "owner@example.com").tokens();
    var successor = sessions.refresh(initial.refreshToken()).orElseThrow();
    dsl.execute(
        "update auth_refresh_tokens set issued_at = now() - interval '2 days', expires_at = now() - interval '1 day' where consumed_at is not null");
    assertThat(sessions.refresh(initial.refreshToken())).isEmpty();
    assertThat(sessions.refresh(successor.refreshToken())).isEmpty();
  }

  @Test
  void expiredOrMismatchedSessionCannotAuthenticateOrRefresh() throws Exception {
    var login = google("subject", "owner@example.com");
    UUID id = sessionId(login.tokens());
    String mismatch =
        jwt.generateAccessToken(UUID.randomUUID(), id, java.time.Instant.now().plusSeconds(900))
            .token();
    mvc.perform(get("/api/me").cookie(new Cookie("access_token", mismatch)))
        .andExpect(status().isUnauthorized());
    dsl.execute(
        """
        update auth_sessions set created_at = now() - interval '10 days',
        last_refreshed_at = now() - interval '8 days', inactivity_expires_at = now() - interval '1 day'
        where id = ?
        """,
        id);
    mvc.perform(get("/api/me").cookie(access(login.tokens()))).andExpect(status().isUnauthorized());
    assertThat(sessions.refresh(login.tokens().refreshToken())).isEmpty();
  }

  @Test
  void sessionLookupFailureFailsClosedWithoutCookiesOrSensitiveError() throws Exception {
    var login = google("subject", "owner@example.com");
    dsl.execute("alter table auth_sessions rename to auth_sessions_unavailable");
    try {
      mvc.perform(get("/api/me").cookie(access(login.tokens())))
          .andExpect(status().isServiceUnavailable())
          .andExpect(jsonPath("$.code").value("AUTH_SERVICE_UNAVAILABLE"))
          .andExpect(header().exists("X-Request-Id"))
          .andExpect(cookie().doesNotExist("access_token"));
    } finally {
      dsl.execute("alter table auth_sessions_unavailable rename to auth_sessions");
    }
  }

  @Test
  void concurrentLoginsNeverExceedTenSessions() throws Exception {
    try (var pool = Executors.newFixedThreadPool(12)) {
      var start = new CountDownLatch(1);
      var attempts =
          IntStream.range(0, 16)
              .mapToObj(
                  i ->
                      pool.submit(
                          () -> {
                            start.await();
                            return google("same-subject", "owner@example.com");
                          }))
              .toList();
      start.countDown();
      for (var attempt : attempts) attempt.get(20, TimeUnit.SECONDS);
    }
    assertThat(dsl.fetchOne("select count(*) from users").get(0, Integer.class)).isEqualTo(1);
    assertThat(dsl.fetchOne("select count(*) from user_identities").get(0, Integer.class))
        .isEqualTo(1);
    assertThat(
            dsl.fetchOne("select count(*) from auth_sessions where revoked_at is null")
                .get(0, Integer.class))
        .isEqualTo(10);
    assertThat(
            dsl.fetchOne(
                    "select count(*) from auth_sessions where revocation_reason = 'session_limit'")
                .get(0, Integer.class))
        .isEqualTo(6);
  }

  @Test
  void logoutWorksWithOnlyRefreshAndLogoutAllRevokesEverySession() throws Exception {
    var first = google("subject", "owner@example.com").tokens();
    var second = google("subject", "owner@example.com").tokens();
    mvc.perform(
            post("/auth/logout")
                .with(csrf())
                .cookie(refresh(first), new Cookie("access_token", "expired")))
        .andExpect(status().isOk())
        .andExpect(cookie().maxAge("access_token", 0))
        .andExpect(cookie().maxAge("refresh_token", 0));
    assertThat(sessions.refresh(first.refreshToken())).isEmpty();
    mvc.perform(get("/api/me").cookie(access(second))).andExpect(status().isOk());
    var thirdLogin = google("subject", "owner@example.com");
    var third = thirdLogin.tokens();
    var control = google("control-subject", "control@example.com").tokens();
    mvc.perform(
            post("/auth/logout-all")
                .with(csrf())
                .cookie(access(control), refresh(control))
                .header("X-Expected-User-Id", thirdLogin.response().user().id().toString()))
        .andExpect(status().isForbidden())
        .andExpect(jsonPath("$.code").value("AUTH_IDENTITY_MISMATCH"));
    mvc.perform(get("/api/me").cookie(access(control))).andExpect(status().isOk());
    mvc.perform(get("/api/me").cookie(access(second))).andExpect(status().isOk());
    mvc.perform(get("/api/me").cookie(access(third))).andExpect(status().isOk());
    mvc.perform(
            post("/auth/logout-all")
                .with(csrf())
                .cookie(access(second), refresh(second))
                .header("X-Expected-User-Id", thirdLogin.response().user().id().toString()))
        .andExpect(status().isNoContent());
    assertThat(sessions.refresh(third.refreshToken())).isEmpty();
    mvc.perform(get("/api/me").cookie(access(third))).andExpect(status().isUnauthorized());
    mvc.perform(get("/api/me").cookie(access(control))).andExpect(status().isOk());
  }

  @Test
  void resetImmediatelyRevokesEveryIssuedAccessToken() throws Exception {
    var user = verifiedPasswordUser("owner@example.com");
    var passwordLogin = auth.login(new LoginRequest(user.email(), "Password1"));
    var googleLogin = google("subject", user.email());
    assertThat(googleLogin.response().user().id().equals(user.id()))
        .as("Google and password login resolve to the same user")
        .isTrue();
    String token = recovery.createPasswordResetToken(user.id());

    mvc.perform(resetPasswordRequest(token))
        .andExpect(status().isOk())
        .andExpect(jsonPath("$.ok").value(true))
        .andExpect(header().doesNotExist("Set-Cookie"));

    for (var login : List.of(passwordLogin, googleLogin)) {
      mvc.perform(get("/api/me").cookie(access(login.tokens())))
          .andExpect(status().isUnauthorized());
      assertThat(sessions.refresh(login.tokens().refreshToken())).isEmpty();
    }
    assertThatThrownBy(() -> auth.login(new LoginRequest(user.email(), "Password1")))
        .isInstanceOfSatisfying(
            ResponseStatusException.class,
            rejection -> assertThat(rejection.getStatusCode().value()).isEqualTo(401));
    var newLogin = auth.login(new LoginRequest(user.email(), "new synthetic passphrase one"));
    mvc.perform(get("/api/me").cookie(access(newLogin.tokens()))).andExpect(status().isOk());
    var linkedLogin = auth.loginWithGoogle(new GoogleIdentity("subject", null, null, false, null));
    assertThat(linkedLogin.response().user().id().equals(user.id()))
        .as("Google subject remains linked to the same user")
        .isTrue();
    mvc.perform(get("/api/me").cookie(access(linkedLogin.tokens()))).andExpect(status().isOk());
  }

  @Test
  void staleResetLinkLeavesGoogleOnlySessionAndIdentityUsable() throws Exception {
    var login = google("subject", "owner@example.com");
    UUID userId = login.response().user().id();
    var before = users.findById(userId).orElseThrow();
    String staleToken = recovery.createPasswordResetToken(userId);

    mvc.perform(
            resetPasswordRequest(staleToken)
                .cookie(access(login.tokens()), refresh(login.tokens())))
        .andExpect(status().isBadRequest())
        .andExpect(jsonPath("$.code").value("INVALID_AUTH_TOKEN"))
        .andExpect(header().doesNotExist("Set-Cookie"));

    assertThat(users.findById(userId).orElseThrow().equals(before))
        .as("Google-only user row is unchanged")
        .isTrue();
    mvc.perform(get("/api/me").cookie(access(login.tokens()))).andExpect(status().isOk());
    mvc.perform(post("/auth/refresh").with(csrf()).cookie(refresh(login.tokens())))
        .andExpect(status().isNoContent());
    var linkedLogin = auth.loginWithGoogle(new GoogleIdentity("subject", null, null, false, null));
    assertThat(linkedLogin.response().user().id().equals(userId))
        .as("Google subject remains linked to the same user")
        .isTrue();
  }

  @Test
  void concurrentPasswordResetsWithTheSameTokenHaveOneWinner() throws Exception {
    var user = verifiedPasswordUser("concurrent-reset@example.com");
    String token = recovery.createPasswordResetToken(user.id());
    var beforeUserLock = new CyclicBarrier(2);
    doAnswer(
            invocation -> {
              // Both requests have discovered the token before either can lock the user.
              beforeUserLock.await(5, TimeUnit.SECONDS);
              return invocation.callRealMethod();
            })
        .when(users)
        .lockById(user.id());

    try (var pool = Executors.newFixedThreadPool(2)) {
      var attempts =
          Stream.of("new synthetic passphrase one", "new synthetic passphrase two")
              .map(
                  replacement ->
                      pool.submit(
                          () -> {
                            try {
                              auth.resetPassword(new ResetPasswordRequest(token, replacement));
                              return true;
                            } catch (InvalidAuthTokenException rejected) {
                              return false;
                            }
                          }))
              .toList();
      boolean firstWon = attempts.get(0).get(15, TimeUnit.SECONDS);
      boolean secondWon = attempts.get(1).get(15, TimeUnit.SECONDS);
      assertThat(firstWon).isNotEqualTo(secondWon);
      String hash = users.findById(user.id()).orElseThrow().passwordHash();
      assertThat(passwords.matches("new synthetic passphrase one", hash)).isEqualTo(firstWon);
      assertThat(passwords.matches("new synthetic passphrase two", hash)).isEqualTo(secondWon);
    }
  }

  @Test
  void failedPasswordResetCommitPreservesPasswordTokenAndSessions() throws Exception {
    var user = verifiedPasswordUser("rollback-reset@example.com");
    var passwordLogin = auth.login(new LoginRequest(user.email(), "Password1"));
    var googleLogin = google("rollback-subject", user.email());
    String token = recovery.createPasswordResetToken(user.id());
    dsl.execute(
        """
        create function auth_test_reject_reset() returns trigger language plpgsql as
        $$ begin raise exception 'synthetic transaction rejection'; end $$
        """);
    dsl.execute(
        """
        create constraint trigger auth_test_reject_reset after update on users
        deferrable initially deferred for each row execute function auth_test_reject_reset()
        """);
    try {
      mvc.perform(resetPasswordRequest(token))
          .andExpect(status().is5xxServerError())
          .andExpect(header().doesNotExist("Set-Cookie"));
    } finally {
      dsl.execute("drop trigger auth_test_reject_reset on users");
      dsl.execute("drop function auth_test_reject_reset()");
    }

    assertThat(users.findById(user.id()).orElseThrow().passwordHash().equals(user.passwordHash()))
        .as("original password hash survived the failed commit")
        .isTrue();
    for (var login : List.of(passwordLogin, googleLogin)) {
      mvc.perform(get("/api/me").cookie(access(login.tokens()))).andExpect(status().isOk());
      assertThat(sessions.refresh(login.tokens().refreshToken()).isPresent()).isTrue();
    }
    // The failed commit also rolled back consumption of the reset credential.
    mvc.perform(resetPasswordRequest(token)).andExpect(status().isOk());
  }

  private static MockHttpServletRequestBuilder resetPasswordRequest(String token) {
    return post("/auth/password/reset")
        .with(csrf())
        .contentType("application/json")
        .content("{\"token\":\"" + token + "\",\"newPassword\":\"new synthetic passphrase one\"}");
  }

  @Test
  void refreshLogoutAndLogoutAllRequireCsrfIncludingRefreshOnlyBrowser() throws Exception {
    var tokens = google("subject", "owner@example.com").tokens();
    for (String path : List.of("/auth/refresh", "/auth/logout", "/auth/logout-all")) {
      mvc.perform(post(path).cookie(refresh(tokens)))
          .andExpect(status().isForbidden())
          .andExpect(jsonPath("$.code").value("CSRF_INVALID"));
      mvc.perform(
              post(path).cookie(refresh(tokens), access(tokens)).header("X-XSRF-TOKEN", "invalid"))
          .andExpect(status().isForbidden())
          .andExpect(jsonPath("$.code").value("CSRF_INVALID"));
    }
    mvc.perform(
            post("/auth/refresh")
                .with(csrf())
                .cookie(refresh(tokens), new Cookie("access_token", "expired")))
        .andExpect(status().isNoContent())
        .andExpect(cookie().httpOnly("refresh_token", true))
        .andExpect(cookie().path("refresh_token", "/auth"))
        .andExpect(cookie().path("access_token", "/"));
  }

  @Test
  void absoluteExpiryCapsRotationAndRejectsTheExpiredSession() throws Exception {
    var initial = google("absolute-subject", "absolute@example.com").tokens();
    UUID id = sessionId(initial);
    dsl.execute(
        """
      update auth_sessions set created_at = now() - interval '29 days',
      absolute_expires_at = now() + interval '30 seconds',
      inactivity_expires_at = now() + interval '30 seconds' where id = ?
      """,
        id);
    var rotated = sessions.refresh(initial.refreshToken()).orElseThrow();
    var absolute =
        dsl.fetchOne("select absolute_expires_at from auth_sessions where id = ?", id)
            .get(0, OffsetDateTime.class)
            .toInstant();
    assertThat(rotated.refreshExpiresAt()).isEqualTo(absolute);
    assertThat(rotated.accessExpiresAt()).isBeforeOrEqualTo(absolute);
    dsl.execute(
        """
      update auth_sessions set created_at = now() - interval '31 days',
      last_refreshed_at = now() - interval '2 days',
      inactivity_expires_at = now() - interval '1 day',
      absolute_expires_at = now() - interval '1 day' where id = ?
      """,
        id);
    assertThat(sessions.refresh(rotated.refreshToken())).isEmpty();
    mvc.perform(get("/api/me").cookie(access(rotated))).andExpect(status().isUnauthorized());
  }

  @Test
  void cleanupIsBoundedAndRetainsActiveReplayHistory() {
    var terminal = google("terminal-subject", "terminal@example.com").tokens();
    UUID id = sessionId(terminal);
    dsl.execute(
        """
      update auth_sessions set created_at = now() - interval '90 days',
      last_refreshed_at = now() - interval '80 days',
      inactivity_expires_at = now() - interval '73 days',
      absolute_expires_at = now() - interval '60 days' where id = ?
      """,
        id);
    dsl.execute("update auth_refresh_tokens set consumed_at = now() where session_id = ?", id);
    dsl.execute(
        """
      insert into auth_refresh_tokens (id, session_id, token_hash, issued_at, expires_at, consumed_at)
      select gen_random_uuid(), ?, decode(md5(n::text) || md5(('cleanup-' || n)::text), 'hex'),
        now() - interval '90 days', now() - interval '83 days', now() - interval '89 days'
      from generate_series(1, 101) n
      """,
        id);
    var active = google("active-subject", "active@example.com").tokens();
    sessions.refresh(active.refreshToken()).orElseThrow();
    dsl.execute(
        """
      update auth_refresh_tokens set issued_at = now() - interval '50 days',
      expires_at = now() - interval '40 days' where session_id = ? and consumed_at is not null
      """,
        sessionId(active));
    var firstInstance =
        new AuthSessionCleanup(dsl, java.time.Clock.systemUTC(), transactionManager);
    firstInstance.afterAuthOperation();
    assertThat(
            dsl.fetchCount(
                org.jooq.impl.DSL.table("auth_refresh_tokens"),
                org.jooq.impl.DSL.field("session_id").eq(id)))
        .isEqualTo(2);
    firstInstance.afterAuthOperation(); // five-minute throttle
    assertThat(
            dsl.fetchCount(
                org.jooq.impl.DSL.table("auth_refresh_tokens"),
                org.jooq.impl.DSL.field("session_id").eq(id)))
        .isEqualTo(2);
    new AuthSessionCleanup(dsl, java.time.Clock.systemUTC(), transactionManager)
        .afterAuthOperation();
    assertThat(
            dsl.fetchCount(
                org.jooq.impl.DSL.table("auth_sessions"), org.jooq.impl.DSL.field("id").eq(id)))
        .isZero();
    assertThat(sessions.refresh(active.refreshToken())).isEmpty();
    assertThat(
            dsl.fetchOne(
                    "select revocation_reason from auth_sessions where id = ?", sessionId(active))
                .get(0, String.class))
        .isEqualTo("refresh_replay");
  }

  @Test
  void differentSubjectsRacingForOneEmailCannotBothLink() throws Exception {
    try (var pool = Executors.newFixedThreadPool(2)) {
      var start = new CountDownLatch(1);
      var attempts =
          IntStream.range(0, 2)
              .mapToObj(
                  index ->
                      pool.submit(
                          () -> {
                            start.await();
                            try {
                              google("racing-subject-" + index, "shared@example.com");
                              return true;
                            } catch (AuthenticationRequiredException rejected) {
                              return false;
                            }
                          }))
              .toList();
      start.countDown();
      int successes = 0;
      for (var attempt : attempts) if (attempt.get(10, TimeUnit.SECONDS)) successes++;
      assertThat(successes).isEqualTo(1);
      assertThat(dsl.fetchCount(org.jooq.impl.DSL.table("user_identities"))).isEqualTo(1);
      assertThat(dsl.fetchCount(org.jooq.impl.DSL.table("auth_sessions"))).isEqualTo(1);
    }
  }

  @Test
  void databaseEnforcesSubjectBoundsAndRevocationReasonPairing() {
    var owner = google("s".repeat(255), "bounds@example.com");
    UUID user = owner.response().user().id();
    assertThatThrownBy(
            () ->
                dsl.execute(
                    "update user_identities set provider_subject = ? where user_id = ?",
                    "s".repeat(256),
                    user))
        .isInstanceOf(org.springframework.dao.DataIntegrityViolationException.class);
    assertThatThrownBy(
            () ->
                dsl.execute(
                    "update user_identities set provider_subject = ? where user_id = ?",
                    "  ",
                    user))
        .isInstanceOf(org.springframework.dao.DataIntegrityViolationException.class);
    assertThatThrownBy(
            () ->
                dsl.execute("update auth_sessions set revoked_at = now() where user_id = ?", user))
        .isInstanceOf(org.springframework.dao.DataIntegrityViolationException.class);
    assertThatThrownBy(
            () ->
                dsl.execute(
                    "update auth_sessions set revoked_at = now(), revocation_reason = ? where user_id = ?",
                    "unbounded-reason",
                    user))
        .isInstanceOf(org.springframework.dao.DataIntegrityViolationException.class);
    google("CASE", "upper@example.com");
    google("case", "lower@example.com");
    assertThat(dsl.fetchCount(org.jooq.impl.DSL.table("user_identities"))).isEqualTo(3);
  }

  @Test
  void concurrentHashChangeBetweenComparisonAndUserLockPreventsSession() throws Exception {
    var user = verifiedPasswordUser("changed-password@example.com");
    var compared = new CountDownLatch(1);
    var changed = new CountDownLatch(1);
    doAnswer(
            invocation -> {
              compared.countDown();
              if (!changed.await(5, TimeUnit.SECONDS))
                throw new IllegalStateException("Hash update timed out");
              return invocation.callRealMethod();
            })
        .when(users)
        .lockById(user.id());
    try (var pool = Executors.newSingleThreadExecutor()) {
      var attempt = pool.submit(() -> assertLoginRejected(user.email(), "Password1"));
      try {
        assertThat(compared.await(5, TimeUnit.SECONDS)).isTrue();
        users.updatePasswordHash(
            user.id(), passwords.hash("new synthetic passphrase"), OffsetDateTime.now());
      } finally {
        changed.countDown();
      }
      attempt.get(10, TimeUnit.SECONDS);
    }
    assertThat(dsl.fetchCount(AUTH_SESSIONS)).isZero();
  }

  @Test
  void commitFailureNeverWritesAuthenticationCookies() throws Exception {
    var user = users.createUser("commit@example.com", passwords.hash("Password1"), "User");
    users.markEmailVerified(user.id(), OffsetDateTime.now());
    var pending =
        users.createUser("commit-claim@gmail.com", passwords.hash("Password1"), "Pending");
    String verification = recovery.createEmailVerificationToken(pending.id());
    dsl.execute(
        """
      create function auth_test_reject_commit() returns trigger language plpgsql as
      $$ begin raise exception 'synthetic transaction rejection'; end $$
      """);
    dsl.execute(
        """
      create constraint trigger auth_test_reject_commit after insert on auth_refresh_tokens
      deferrable initially deferred for each row execute function auth_test_reject_commit()
      """);
    try {
      mvc.perform(
              post("/auth/login")
                  .with(csrf())
                  .contentType("application/json")
                  .content("{\"email\":\"commit@example.com\",\"password\":\"Password1\"}"))
          .andExpect(status().is5xxServerError())
          .andExpect(cookie().doesNotExist("access_token"))
          .andExpect(cookie().doesNotExist("refresh_token"))
          .andExpect(header().exists("X-Request-Id"));
      assertThat(dsl.fetchCount(org.jooq.impl.DSL.table("auth_sessions"))).isZero();
      var token =
          new org.springframework.security.oauth2.core.oidc.OidcIdToken(
              "synthetic-id-token",
              java.time.Instant.now(),
              java.time.Instant.now().plusSeconds(60),
              java.util.Map.of(
                  "sub", "claim-subject", "email", pending.email(), "email_verified", true));
      var principal =
          new org.springframework.security.oauth2.core.oidc.user.DefaultOidcUser(
              List.of(
                  new org.springframework.security.core.authority.SimpleGrantedAuthority(
                      "ROLE_USER")),
              token);
      var authentication =
          new org.springframework.security.oauth2.client.authentication.OAuth2AuthenticationToken(
              principal, principal.getAuthorities(), "google");
      var callbackResponse = new org.springframework.mock.web.MockHttpServletResponse();
      googleHandler.onAuthenticationSuccess(
          new org.springframework.mock.web.MockHttpServletRequest(),
          callbackResponse,
          authentication);
      assertThat(callbackResponse.getRedirectedUrl()).endsWith("/login?oauthError=google");
      assertThat(callbackResponse.getHeaders("Set-Cookie"))
          .hasSize(1)
          .allMatch(
              header ->
                  header.contains(
                          CookieOAuth2AuthorizationRequestRepository
                                  .AUTHORIZATION_REQUEST_COOKIE_NAME
                              + "=")
                      && header.contains("Max-Age=0"));
      assertThat(users.findById(pending.id()).orElseThrow().equals(pending)).isTrue();
      assertThat(identities.hasGoogleIdentity(pending.id())).isFalse();
      assertThat(recovery.findUser(verification, AuthTokenPurpose.EMAIL_VERIFICATION))
          .isEqualTo(pending.id());
      assertThat(dsl.fetchCount(AUTH_SESSIONS)).isZero();
      assertThat(dsl.fetchCount(org.jooq.impl.DSL.table("auth_refresh_tokens"))).isZero();
    } finally {
      dsl.execute("drop trigger auth_test_reject_commit on auth_refresh_tokens");
      dsl.execute("drop function auth_test_reject_commit()");
    }
  }
}
