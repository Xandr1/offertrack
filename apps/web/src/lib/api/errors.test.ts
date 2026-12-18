import { ApiError, getErrorMessage, getPasswordValidationMessage } from "./errors";

const validationError = (field: string, message: string, status = 400, code = "VALIDATION_ERROR") =>
  new ApiError(status, JSON.stringify({ code, fieldErrors: [{ field, message }] }));

describe("password validation wording", () => {
  it.each([
    "Password must be at least 15 characters",
    "Password must be at most 64 characters",
    "Password must be at most 72 UTF-8 bytes",
    "Password must contain valid Unicode",
    "Password must not contain line breaks",
    "Password is too common or predictable. Choose a different password",
  ])("preserves server feedback: %s", message => {
    const error = validationError("newPassword", message);
    expect(getPasswordValidationMessage(error)).toBe(message);
    expect(getErrorMessage(error)).toBe(message);
  });

  it("preserves feedback for other fields", () => {
    const error = validationError("name", "Name must be at most 100 characters");
    expect(getPasswordValidationMessage(error)).toBe("Name must be at most 100 characters");
  });

  it("leaves non-validation failures to the existing error handling", () => {
    expect(getPasswordValidationMessage(new Error("failure"))).toBeNull();
    expect(getPasswordValidationMessage(new ApiError(400, "not json"))).toBeNull();
    expect(getPasswordValidationMessage(validationError("password", "failure", 503))).toBeNull();
    expect(getPasswordValidationMessage(validationError("password", "failure", 400, "INVALID_AUTH_TOKEN"))).toBeNull();
  });
});
