import { ApiError, getErrorMessage } from "./errors";

const validationError = (field: string, message: string, status = 400, code = "VALIDATION_ERROR") =>
  new ApiError(status, JSON.stringify({ code, fieldErrors: [{ field, message }] }));

describe("password validation wording", () => {
  it.each([
    "Use at least 8 characters",
    "Password is too long",
    "Include at least 1 letter",
    "Include at least 1 number",
    "Password must contain valid Unicode",
    "Password must not contain line breaks",
    "Choose a less common password",
  ])("preserves server feedback: %s", message => {
    const error = validationError("newPassword", message);
    expect(getErrorMessage(error)).toBe(message);
  });

  it("preserves feedback for other fields", () => {
    const error = validationError("name", "Name must be at most 100 characters");
    expect(getErrorMessage(error)).toBe("Name must be at most 100 characters");
  });

  it("leaves non-validation failures to the existing error handling", () => {
    expect(getErrorMessage(new ApiError(400, "not json"))).toBe("Please check the form fields.");
    expect(getErrorMessage(validationError("password", "failure", 503))).toBe("Something went wrong on the server. Try again.");
    expect(getErrorMessage(validationError("password", "failure", 400, "INVALID_AUTH_TOKEN"))).toBe("Link is invalid or expired.");
  });
});
