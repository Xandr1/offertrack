package com.offertrack.config;

import org.springframework.boot.EnvironmentPostProcessor;
import org.springframework.boot.SpringApplication;
import org.springframework.boot.context.config.ConfigDataEnvironmentPostProcessor;
import org.springframework.core.Ordered;
import org.springframework.core.env.ConfigurableEnvironment;

public final class ProtectedConfigurationEnvironmentPostProcessor
    implements EnvironmentPostProcessor, Ordered {
  public static final int ORDER = ConfigDataEnvironmentPostProcessor.ORDER + 1;

  @Override
  public void postProcessEnvironment(
      ConfigurableEnvironment environment, SpringApplication application) {
    if (ProtectedProfiles.isProtected(environment)) {
      var snapshot = ProtectedConfigurationSnapshot.from(environment);
      if (application.getAllSources().contains(com.offertrack.runtime.AuthMailProcess.class)) {
        InfrastructureConfigurationRules.validateDatabase(snapshot);
        InfrastructureConfigurationRules.validateMail(snapshot);
        WebSecurityConfigurationRules.validateWebUrl(snapshot);
        ConfigurationRuleSupport.requireSecret(
            snapshot.rateLimitKeySecret(),
            "app.rate-limit.key-secret",
            32,
            com.offertrack.ratelimit.RateLimitProperties.LOCAL_KEY_SECRET);
      } else {
        ProtectedConfigurationRules.validate(snapshot);
      }
    }
  }

  @Override
  public int getOrder() {
    return ORDER;
  }
}
