package com.offertrack.auth;

import com.offertrack.auth.dto.*;
import com.offertrack.users.User;
import com.offertrack.users.UserRepository;
import java.time.Clock;
import java.time.OffsetDateTime;
import java.util.Locale;
import java.util.Objects;
import java.util.Optional;
import java.util.UUID;
import org.springframework.http.HttpStatus;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Isolation;
import org.springframework.transaction.annotation.Transactional;
import org.springframework.util.StringUtils;
import org.springframework.web.server.ResponseStatusException;

@Service
@Transactional(isolation = Isolation.READ_COMMITTED, timeout = 10)
public class AuthService {
  private final UserRepository userRepository;
  private final PasswordService passwordService;
  private final AuthSessionService sessions;
  private final UserIdentityRepository identities;
  private final AuthTokenService authTokenService;
  private final AuthMailOutbox outbox;
  private final Clock clock;

  public AuthService(
      UserRepository userRepository,
      PasswordService passwordService,
      AuthSessionService sessions,
      UserIdentityRepository identities,
      AuthTokenService authTokenService,
      AuthMailOutbox outbox,
      Clock clock) {
    this.userRepository = userRepository;
    this.passwordService = passwordService;
    this.sessions = sessions;
    this.identities = identities;
    this.authTokenService = authTokenService;
    this.outbox = outbox;
    this.clock = clock;
  }

  public RegisterResponse register(RegisterRequest request, String proof) {
    String email = normalizeEmail(request.email());
    String passwordHash = passwordService.hash(request.password());
    userRepository.insertPendingIfAbsent(email, OffsetDateTime.now(clock));
    pendingRegistration(email)
        .ifPresent(
            user -> {
              UUID mailId = outbox.enqueue(user, AuthMailPurpose.EMAIL_VERIFICATION);
              // A repeated submit must never rebind an already queued or in-flight link.
              if (mailId != null)
                authTokenService.saveRegistration(user.id(), mailId, proof, passwordHash);
            });
    return new RegisterResponse(true);
  }

  public AuthResult login(LoginRequest request) {
    User discovered = userRepository.findByEmail(normalizeEmail(request.email())).orElse(null);
    String hash = discovered == null ? null : discovered.passwordHash();
    boolean matches = passwordService.matches(request.password(), hash);
    if (hash == null || !matches) throw invalidPassword();
    User user = userRepository.lockById(discovered.id()).orElseThrow(AuthService::invalidPassword);
    if (!Objects.equals(hash, user.passwordHash())) throw invalidPassword();
    if (user.emailVerifiedAt() == null) throw new EmailNotVerifiedException();
    return buildAuthResult(user);
  }

  public AuthResult loginWithGoogle(GoogleIdentity identity) {
    identities.lockGoogleSubject(identity.subject());
    UUID linked = identities.findGoogleUser(identity.subject()).orElse(null);
    if (linked != null) {
      return buildAuthResult(
          userRepository.lockById(linked).orElseThrow(AuthenticationRequiredException::new));
    }
    if (!identity.hasAuthoritativeEmail()) throw new AuthenticationRequiredException();
    String email = normalizeEmail(identity.email());
    OffsetDateTime now = OffsetDateTime.now(clock);
    String displayName = normalizeGoogleDisplayName(identity.name());
    userRepository.insertVerifiedOAuthUserIfAbsent(email, displayName, now);
    User user = userRepository.lockByEmail(email).orElseThrow(AuthenticationRequiredException::new);
    if (identities.hasGoogleIdentity(user.id())) throw new AuthenticationRequiredException();
    now = OffsetDateTime.now(clock);
    if (user.emailVerifiedAt() == null) {
      user = userRepository.claimUnverified(user.id(), displayName, now);
      sessions.revokeAllLocked(user.id(), SessionRevocationReason.OAUTH_ACCOUNT_CLAIM);
      authTokenService.consumeAllForUser(user.id());
      outbox.cancelLinks(user.id());
    }
    if (!identities.linkGoogle(user.id(), identity.subject(), now))
      throw new AuthenticationRequiredException();
    return buildAuthResult(user);
  }

  public VerifyEmailResponse verifyEmail(VerifyEmailRequest request) {
    UUID userId = authTokenService.findUser(request.token(), AuthTokenPurpose.EMAIL_VERIFICATION);
    String passwordHash = passwordService.hash(request.newPassword());
    lockPendingRegistration(userId);
    return completeRegistration(
        userId, request.token(), passwordHash, request.name(), OffsetDateTime.now(clock));
  }

  public VerifyEmailResponse confirmEmail(String token, String proof) {
    UUID userId = authTokenService.findUser(token, AuthTokenPurpose.EMAIL_VERIFICATION);
    lockPendingRegistration(userId);
    OffsetDateTime now = OffsetDateTime.now(clock);
    return authTokenService
        .pendingPassword(userId, token, proof, now)
        .map(hash -> completeRegistration(userId, token, hash, null, now))
        .orElseGet(() -> new VerifyEmailResponse(false));
  }

  private void lockPendingRegistration(UUID userId) {
    userRepository
        .lockById(userId)
        .filter(this::isPendingRegistration)
        .orElseThrow(InvalidAuthTokenException::new);
    if (sessions.hasActiveSessionLocked(userId)) throw new InvalidAuthTokenException();
  }

  private VerifyEmailResponse completeRegistration(
      UUID userId, String token, String passwordHash, String name, OffsetDateTime now) {
    authTokenService.consumeToken(userId, token, AuthTokenPurpose.EMAIL_VERIFICATION, now);
    userRepository.completeRegistration(userId, passwordHash, name, now);
    authTokenService.consumeAllForUser(userId);
    outbox.cancelLinks(userId);
    return new VerifyEmailResponse(true);
  }

  public GenericSuccessResponse resendVerificationEmail(
      ResendVerificationRequest request, String proof) {
    pendingRegistration(normalizeEmail(request.email()))
        .ifPresent(
            user -> {
              UUID mailId = outbox.enqueue(user, AuthMailPurpose.EMAIL_VERIFICATION);
              if (mailId != null) authTokenService.attachResend(user.id(), mailId, proof);
            });
    return new GenericSuccessResponse(true);
  }

  private Optional<User> pendingRegistration(String email) {
    return userRepository.lockByEmail(email).filter(this::isPendingRegistration);
  }

  private boolean isPendingRegistration(User user) {
    return user.emailVerifiedAt() == null && !identities.hasGoogleIdentity(user.id());
  }

  private static boolean canResetPassword(User user) {
    return user.emailVerifiedAt() != null && user.passwordHash() != null;
  }

  public GenericSuccessResponse forgotPassword(ForgotPasswordRequest request) {
    userRepository
        .lockByEmail(normalizeEmail(request.email()))
        .filter(AuthService::canResetPassword)
        .ifPresent(user -> outbox.enqueue(user, AuthMailPurpose.PASSWORD_RESET));
    return new GenericSuccessResponse(true);
  }

  public GenericSuccessResponse resetPassword(ResetPasswordRequest request) {
    UUID userId = authTokenService.findUser(request.token(), AuthTokenPurpose.PASSWORD_RESET);
    String passwordHash = passwordService.hash(request.newPassword());
    User user =
        userRepository
            .lockById(userId)
            .filter(AuthService::canResetPassword)
            .orElseThrow(InvalidAuthTokenException::new);
    // Session locks precede recovery-token writes, consistently with Google claiming.
    sessions.revokeAllLocked(userId, SessionRevocationReason.PASSWORD_RESET);
    OffsetDateTime now = OffsetDateTime.now(clock);
    authTokenService.consumeToken(userId, request.token(), AuthTokenPurpose.PASSWORD_RESET, now);
    userRepository.updatePasswordHash(userId, passwordHash, now);
    authTokenService.consumeActivePasswordResetTokens(userId);
    outbox.cancelLinks(userId);
    outbox.enqueue(user, AuthMailPurpose.PASSWORD_CHANGED);
    return new GenericSuccessResponse(true);
  }

  private AuthResult buildAuthResult(User user) {
    SessionTokens tokens = sessions.create(user.id());
    AuthResponse response =
        new AuthResponse(new AuthResponse.UserSummary(user.id(), user.email(), user.name()));
    return new AuthResult(tokens, response);
  }

  private static ResponseStatusException invalidPassword() {
    return new ResponseStatusException(HttpStatus.UNAUTHORIZED, "Invalid email or password");
  }

  private static String normalizeEmail(String email) {
    return email.trim().toLowerCase(Locale.ROOT);
  }

  private String normalizeGoogleDisplayName(String name) {
    if (!StringUtils.hasText(name)) return null;
    String normalized = name.trim();
    return normalized.substring(0, Math.min(normalized.length(), 255));
  }

  public record AuthResult(SessionTokens tokens, AuthResponse response) {
    public String accessToken() {
      return tokens.accessToken();
    }

    @Override
    public String toString() {
      return "AuthResult[redacted]";
    }
  }
}
