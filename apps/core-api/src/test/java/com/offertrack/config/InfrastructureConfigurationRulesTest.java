package com.offertrack.config;

import static org.assertj.core.api.Assertions.assertThatCode;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import java.util.function.UnaryOperator;
import org.junit.jupiter.api.Test;
import org.springframework.mock.env.MockEnvironment;

class InfrastructureConfigurationRulesTest {
  @Test
  void protectedServerAndMailWorkerRejectNonliteralJavaMailTlsValues() {
    var processor = new ProtectedConfigurationEnvironmentPostProcessor();
    for (Class<?> source :
        java.util.List.of(
            com.offertrack.CoreApiApplication.class,
            com.offertrack.runtime.AuthMailProcess.class)) {
      for (String property :
          java.util.List.of(
              "mail.smtp.starttls.enable",
              "mail.smtp.starttls.required",
              "mail.smtp.ssl.checkserveridentity")) {
        String key = "spring.mail.properties." + property;
        for (String invalid : java.util.List.of(" true", "true ", "true\n", "\rtrue", "false")) {
          var env = ProtectedConfigurationRulesTest.validEnvironment().withProperty(key, invalid);
          env.setActiveProfiles("staging");
          assertThatThrownBy(
                  () ->
                      processor.postProcessEnvironment(
                          env, new org.springframework.boot.SpringApplication(source)))
              .isInstanceOf(IllegalStateException.class)
              .hasMessageContaining(key);
        }
        var env = ProtectedConfigurationRulesTest.validEnvironment().withProperty(key, "TrUe");
        env.setActiveProfiles("staging");
        assertThatCode(
                () ->
                    processor.postProcessEnvironment(
                        env, new org.springframework.boot.SpringApplication(source)))
            .doesNotThrowAnyException();
      }
    }
  }

  @Test
  void validatesInfrastructureIndependently() {
    ProtectedConfigurationSnapshot configuration =
        configuration(ProtectedConfigurationRulesTest.validEnvironment());

    assertThatCode(() -> InfrastructureConfigurationRules.validate(configuration))
        .doesNotThrowAnyException();
  }

  @Test
  void protectedServerAndPureMigrationValidationMakeTheSameDatabaseDecisions() {
    for (UnaryOperator<MockEnvironment> invalidCase :
        java.util.List.<UnaryOperator<MockEnvironment>>of(
            environment ->
                environment.withProperty(
                    "spring.datasource.url", "jdbc:postgresql://127.0.0.1:5432/offertrack"),
            environment ->
                environment.withProperty(
                    "spring.datasource.url", "jdbc:postgresql://database.example.com/offertrack"),
            environment -> environment.withProperty("spring.datasource.username", "usr"),
            environment -> environment.withProperty("spring.datasource.password", "password"))) {
      MockEnvironment environment =
          invalidCase.apply(ProtectedConfigurationRulesTest.validEnvironment());
      DatabaseConfiguration database =
          new DatabaseConfiguration(
              environment.getProperty("spring.datasource.url"),
              environment.getProperty("spring.datasource.username"),
              environment.getProperty("spring.datasource.password"));

      assertThatThrownBy(
              () ->
                  InfrastructureConfigurationRules.validateDatabase(
                      ProtectedConfigurationSnapshot.from(environment)))
          .as("server validation for %s", database)
          .isInstanceOf(IllegalStateException.class);
      assertThatThrownBy(
              () ->
                  DatabaseConfigurationValidator.validate(
                      database,
                      DatabaseConfigurationValidator.Policy.PROTECTED,
                      DatabaseConfigurationValidator.PropertyNames.migrationEnvironment()))
          .as("migration validation for %s", database)
          .isInstanceOf(DatabaseConfigurationValidationException.class);
    }
  }

  private static ProtectedConfigurationSnapshot configuration(MockEnvironment environment) {
    return ProtectedConfigurationSnapshot.from(environment);
  }
}
