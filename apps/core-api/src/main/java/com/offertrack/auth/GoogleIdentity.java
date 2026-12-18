package com.offertrack.auth;

import jakarta.mail.internet.AddressException;
import jakarta.mail.internet.InternetAddress;
import java.nio.charset.StandardCharsets;
import java.util.Locale;
import java.util.regex.Pattern;

/** A validated, case-sensitive OIDC subject. Email is never its lookup key. */
public record GoogleIdentity(
    String subject, String email, String name, boolean emailVerified, Object hostedDomain) {
  private static final Pattern DOMAIN =
      Pattern.compile(
          "(?i)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+");

  public boolean hasAuthoritativeEmail() {
    if (!emailVerified
        || email == null
        || email.length() > 255
        || email.chars().anyMatch(Character::isISOControl)
        || !StandardCharsets.UTF_8.newEncoder().canEncode(email)) return false;
    String address = email.trim().toLowerCase(Locale.ROOT);
    if (address.length() > 255) return false;
    int at = address.lastIndexOf('@');
    if (at <= 0 || at > 64 || !validDomain(address.substring(at + 1))) return false;
    try {
      InternetAddress parsed = new InternetAddress(address, true);
      parsed.validate();
      if (!address.equals(parsed.getAddress())) return false;
    } catch (AddressException exception) {
      return false;
    }
    if (hostedDomain != null && (!(hostedDomain instanceof String domain) || !validDomain(domain)))
      return false;
    return address.substring(at + 1).equals("gmail.com") || hostedDomain != null;
  }

  private static boolean validDomain(String domain) {
    return domain.length() <= 253
        && DOMAIN.matcher(domain).matches()
        && Character.isLetter(domain.charAt(domain.lastIndexOf('.') + 1));
  }

  public GoogleIdentity {
    if (subject == null
        || subject.isBlank()
        || subject.length() > 255
        || subject.chars().anyMatch(character -> character == 0 || character > 127)) {
      throw new IllegalArgumentException("Invalid Google identity");
    }
  }

  @Override
  public String toString() {
    return "GoogleIdentity[redacted]";
  }
}
