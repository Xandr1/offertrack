import { Input } from "@/components/ui/input";
import { passwordHelp } from "@/lib/auth/new-password";
import { textStyles } from "@/lib/styles";

type NewPasswordFieldProps = {
  id: string;
  label?: string;
  value: string;
  onChange: (value: string) => void;
};

export function NewPasswordField({ id, label = "New password", value, onChange }: NewPasswordFieldProps) {
  const helpId = id + "-help";
  return (
    <div>
      <label className={`block ${textStyles.label}`} htmlFor={id}>{label}</label>
      <Input
        id={id}
        autoComplete="new-password"
        aria-describedby={helpId}
        value={value}
        onChange={(event) => onChange(event.target.value)}
        type="password"
        variant="auth"
        required
      />
      <p className={`${textStyles.helper} text-balance`} id={helpId}>{passwordHelp}</p>
    </div>
  );
}
