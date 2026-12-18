package com.offertrack.config;

import static com.offertrack.config.ConfigurationRuleSupport.invalid;
import static com.offertrack.config.ConfigurationRuleSupport.requireBoolean;
import static com.offertrack.config.ConfigurationRuleSupport.requireCredential;
import static com.offertrack.config.ConfigurationRuleSupport.requirePort;
import static com.offertrack.config.ConfigurationRuleSupport.requireText;

import java.util.Locale;
import java.util.Set;
import org.springframework.util.StringUtils;

final class InfrastructureConfigurationRules {
  private static final String LOCAL_OAUTH_CLIENT_ID = "local-google-client-id";
  private static final String LOCAL_OAUTH_CLIENT_SECRET = "local-google-client-secret";
  private static final Set<String> FORWARD_HEADER_STRATEGIES =
      Set.of("none", "framework", "native");

  private InfrastructureConfigurationRules() {}

  static void validate(ProtectedConfigurationSnapshot configuration) {
    validateDatabase(configuration);
    requirePort(configuration.serverPort(), "server.port");
    validateMail(configuration);
    validateGoogle(configuration);
  }

  static void validateDatabase(ProtectedConfigurationSnapshot configuration) {
    try {
      DatabaseConfigurationValidator.validate(
          new DatabaseConfiguration(
              configuration.databaseUrl(),
              configuration.databaseUsername(),
              configuration.databasePassword()),
          DatabaseConfigurationValidator.Policy.PROTECTED,
          DatabaseConfigurationValidator.PropertyNames.springDatasource());
    } catch (DatabaseConfigurationValidationException exception) {
      throw ConfigurationRuleSupport.invalidException(exception.property());
    }
  }

  static void validateMail(ProtectedConfigurationSnapshot configuration) {
    if (!"smtp".equals(configuration.smtpProtocol())) invalid("spring.mail.protocol");
    if (StringUtils.hasText(configuration.smtpJndiName())) invalid("spring.mail.jndi-name");
    HostValidation.requireExplicitNonLoopbackHost(configuration.smtpHost(), "spring.mail.host");
    requirePort(configuration.smtpPort(), "spring.mail.port");
    boolean hasUsername = StringUtils.hasText(configuration.smtpUsername());
    boolean hasPassword = StringUtils.hasText(configuration.smtpPassword());
    if (hasUsername != hasPassword) {
      invalid(hasUsername ? "spring.mail.password" : "spring.mail.username");
    }
    requireBoolean(
        configuration.smtpStarttlsEnabled(), "spring.mail.properties.mail.smtp.starttls.enable");
    if (!Boolean.parseBoolean(configuration.smtpStarttlsEnabled().trim())) {
      invalid("spring.mail.properties.mail.smtp.starttls.enable");
    }
    requireBoolean(
        configuration.smtpStarttlsRequired(), "spring.mail.properties.mail.smtp.starttls.required");
    if (!Boolean.parseBoolean(configuration.smtpStarttlsRequired().trim())) {
      invalid("spring.mail.properties.mail.smtp.starttls.required");
    }
    requireBoolean(
        configuration.smtpCheckServerIdentity(),
        "spring.mail.properties.mail.smtp.ssl.checkserveridentity");
    if (!Boolean.parseBoolean(configuration.smtpCheckServerIdentity().trim()))
      invalid("spring.mail.properties.mail.smtp.ssl.checkserveridentity");
    if (StringUtils.hasText(configuration.smtpTrust()))
      invalid("spring.mail.properties.mail.smtp.ssl.trust");
    if (StringUtils.hasText(configuration.smtpSocketFactory()))
      invalid("spring.mail.properties.mail.smtp.socketFactory");
    if (StringUtils.hasText(configuration.smtpSocketFactoryClass()))
      invalid("spring.mail.properties.mail.smtp.socketFactory.class");
    if (StringUtils.hasText(configuration.smtpSslSocketFactory()))
      invalid("spring.mail.properties.mail.smtp.ssl.socketFactory");
    if (StringUtils.hasText(configuration.smtpSslSocketFactoryClass()))
      invalid("spring.mail.properties.mail.smtp.ssl.socketFactory.class");
    if (Boolean.parseBoolean(configuration.smtpSslEnable()))
      invalid("spring.mail.properties.mail.smtp.ssl.enable");
    if (Boolean.parseBoolean(configuration.mailDebug()))
      invalid("spring.mail.properties.mail.debug");
    if (hasUsername) {
      requireCredential(
          configuration.smtpUsername(), "spring.mail.username", 1, "username", "changeme");
      requireCredential(
          configuration.smtpPassword(), "spring.mail.password", 12, "password", "changeme");
    }
    requireSmtpTimeout(
        configuration.smtpConnectionTimeout(),
        "spring.mail.properties.mail.smtp.connectiontimeout");
    requireSmtpTimeout(configuration.smtpReadTimeout(), "spring.mail.properties.mail.smtp.timeout");
    requireSmtpTimeout(
        configuration.smtpWriteTimeout(), "spring.mail.properties.mail.smtp.writetimeout");
    requireText(configuration.mailFrom(), "app.mail.from");
    if (!configuration.mailFrom().contains("@")) {
      invalid("app.mail.from");
    }
  }

  private static void requireSmtpTimeout(String value, String property) {
    requireText(value, property);
    try {
      int millis = Integer.parseInt(value);
      if (millis < 1 || millis > 30_000) invalid(property);
    } catch (NumberFormatException exception) {
      invalid(property);
    }
  }

  private static void validateGoogle(ProtectedConfigurationSnapshot configuration) {
    String idProperty = "spring.security.oauth2.client.registration.google.client-id";
    String secretProperty = "spring.security.oauth2.client.registration.google.client-secret";
    requireText(configuration.googleClientId(), idProperty);
    requireText(configuration.googleClientSecret(), secretProperty);
    if (LOCAL_OAUTH_CLIENT_ID.equals(configuration.googleClientId().trim())) {
      invalid(idProperty);
    }
    if (LOCAL_OAUTH_CLIENT_SECRET.equals(configuration.googleClientSecret().trim())) {
      invalid(secretProperty);
    }
    requireCredential(
        configuration.googleClientSecret(), secretProperty, 16, LOCAL_OAUTH_CLIENT_SECRET);
  }

  static void validateForwardHeaders(String value) {
    requireText(value, "server.forward-headers-strategy");
    if (!FORWARD_HEADER_STRATEGIES.contains(value.trim().toLowerCase(Locale.ROOT))) {
      invalid("server.forward-headers-strategy");
    }
  }
}
