package com.offertrack.config;

import java.util.List;
import java.util.Map;
import org.springframework.boot.context.properties.bind.Bindable;
import org.springframework.boot.context.properties.bind.Binder;
import org.springframework.core.env.Environment;

public record ProtectedConfigurationSnapshot(
    String databaseUrl,
    String databaseUsername,
    String databasePassword,
    String serverPort,
    String smtpProtocol,
    String smtpJndiName,
    String smtpHost,
    String smtpPort,
    String smtpUsername,
    String smtpPassword,
    String smtpStarttlsEnabled,
    String smtpStarttlsRequired,
    String smtpCheckServerIdentity,
    String smtpTrust,
    String smtpSocketFactory,
    String smtpSocketFactoryClass,
    String smtpSslSocketFactory,
    String smtpSslSocketFactoryClass,
    String smtpSslEnable,
    String mailDebug,
    String smtpConnectionTimeout,
    String smtpReadTimeout,
    String smtpWriteTimeout,
    String mailFrom,
    String googleClientId,
    String googleClientSecret,
    String jwtSecret,
    String jwtAccessTokenTtl,
    String oauthCookieSecret,
    String rateLimitKeySecret,
    String dependencyHealthKey,
    String rateLimitFailOpen,
    String webUrl,
    String corsAllowedOrigins,
    String accessCookieName,
    String accessCookiePath,
    String accessCookieDomain,
    String accessCookieSecure,
    String accessCookieSameSite,
    String aiServiceBaseUrl,
    String aiServiceInternalApiKey,
    String aiServiceAuthMode,
    String aiServiceAudience,
    String forwardHeadersStrategy,
    List<RateLimitPolicyValue> rateLimitPolicies,
    String corePublicUrl,
    String googleRedirectUri,
    String sessionInactivityTtl,
    String sessionAbsoluteTtl,
    String sessionMaxActive) {
  private static final List<String> RATE_LIMIT_POLICY_NAMES =
      List.of(
          "auth-mail-request-email",
          "auth-mail-request-ip",
          "login-email",
          "login-ip",
          "registration-email",
          "registration-ip",
          "verification-resend-email",
          "verification-resend-ip",
          "email-verification-token",
          "email-verification-ip",
          "forgot-password-email",
          "forgot-password-ip",
          "reset-password-token",
          "reset-password-ip",
          "refresh-ip",
          "ai-user-minute",
          "ai-user-day");

  public static ProtectedConfigurationSnapshot from(Environment environment) {
    Map<String, String> mailProperties =
        Binder.get(environment)
            .bind("spring.mail.properties", Bindable.mapOf(String.class, String.class))
            .orElse(Map.of());
    return new ProtectedConfigurationSnapshot(
        environment.getProperty("spring.datasource.url"),
        environment.getProperty("spring.datasource.username"),
        environment.getProperty("spring.datasource.password"),
        environment.getProperty("server.port"),
        environment.getProperty("spring.mail.protocol", "smtp"),
        environment.getProperty("spring.mail.jndi-name"),
        environment.getProperty("spring.mail.host"),
        environment.getProperty("spring.mail.port"),
        environment.getProperty("spring.mail.username"),
        environment.getProperty("spring.mail.password"),
        mailProperties.get("mail.smtp.starttls.enable"),
        mailProperties.get("mail.smtp.starttls.required"),
        mailProperties.get("mail.smtp.ssl.checkserveridentity"),
        mailProperties.get("mail.smtp.ssl.trust"),
        mailProperties.get("mail.smtp.socketFactory"),
        mailProperties.get("mail.smtp.socketFactory.class"),
        mailProperties.get("mail.smtp.ssl.socketFactory"),
        mailProperties.get("mail.smtp.ssl.socketFactory.class"),
        mailProperties.get("mail.smtp.ssl.enable"),
        mailProperties.get("mail.debug"),
        mailProperties.get("mail.smtp.connectiontimeout"),
        mailProperties.get("mail.smtp.timeout"),
        mailProperties.get("mail.smtp.writetimeout"),
        environment.getProperty("app.mail.from"),
        environment.getProperty("spring.security.oauth2.client.registration.google.client-id"),
        environment.getProperty("spring.security.oauth2.client.registration.google.client-secret"),
        environment.getProperty("app.jwt.secret"),
        environment.getProperty("app.jwt.access-token-ttl"),
        environment.getProperty("app.oauth.authorization-request-cookie-signing-secret"),
        environment.getProperty("app.rate-limit.key-secret"),
        environment.getProperty("app.management.dependency-health-key"),
        environment.getProperty("app.rate-limit.fail-open"),
        environment.getProperty("app.web.url"),
        environment.getProperty("app.cors.allowed-origins"),
        environment.getProperty("app.auth.cookie.name"),
        environment.getProperty("app.auth.cookie.path"),
        environment.getProperty("app.auth.cookie.domain"),
        environment.getProperty("app.auth.cookie.secure"),
        environment.getProperty("app.auth.cookie.same-site"),
        environment.getProperty("app.ai-service.base-url"),
        environment.getProperty("app.ai-service.internal-api-key"),
        environment.getProperty("app.ai-service.auth-mode"),
        environment.getProperty("app.ai-service.audience"),
        environment.getProperty("server.forward-headers-strategy"),
        RATE_LIMIT_POLICY_NAMES.stream()
            .map(
                name -> {
                  String prefix = "app.rate-limit." + name;
                  return new RateLimitPolicyValue(
                      prefix,
                      environment.getProperty(prefix + ".max-attempts"),
                      environment.getProperty(prefix + ".window"));
                })
            .toList(),
        environment.getProperty("app.core.public-url"),
        environment.getProperty("spring.security.oauth2.client.registration.google.redirect-uri"),
        environment.getProperty("app.auth.session.inactivity-ttl"),
        environment.getProperty("app.auth.session.absolute-ttl"),
        environment.getProperty("app.auth.session.max-active"));
  }

  public record RateLimitPolicyValue(String propertyPrefix, String maxAttempts, String window) {}
}
