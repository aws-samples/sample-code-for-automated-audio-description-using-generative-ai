import {
  Select,
  SelectTrigger,
  SelectValue,
  SelectContent,
  SelectItem,
} from "@/components/ui/select";
import { NARRATION_LANGUAGES, findLanguage } from "../languages";

interface LanguageSelectorProps {
  languageCode: string;
  voiceId: string;
  onChange: (languageCode: string, voiceId: string) => void;
}

const triggerClass =
  "flex-1 min-w-[160px] bg-[var(--surface-container-lowest)] text-[var(--on-surface)] border-none focus:ring-2 focus:ring-[var(--primary-glow)]";

function LanguageSelector({ languageCode, voiceId, onChange }: LanguageSelectorProps) {
  const language = findLanguage(languageCode);

  return (
    <div className="flex flex-col gap-2">
      <div className="flex items-center gap-3 flex-wrap">
        <label
          id="narration-language-label"
          className="font-semibold text-sm text-[var(--on-surface)] whitespace-nowrap"
        >
          Narration language
        </label>
        <Select
          value={languageCode}
          onValueChange={(code) => onChange(code, findLanguage(code).voices[0])}
        >
          <SelectTrigger className={triggerClass} aria-labelledby="narration-language-label">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            {NARRATION_LANGUAGES.map((l) => (
              <SelectItem key={l.code} value={l.code}>
                {l.name} ({l.code})
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </div>
      <div className="flex items-center gap-3 flex-wrap">
        <label
          id="narration-voice-label"
          className="font-semibold text-sm text-[var(--on-surface)] whitespace-nowrap"
        >
          Voice
        </label>
        <Select value={voiceId} onValueChange={(v) => onChange(languageCode, v)}>
          <SelectTrigger className={triggerClass} aria-labelledby="narration-voice-label">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            {language.voices.map((v) => (
              <SelectItem key={v} value={v}>
                {v}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      </div>
      <p className="text-xs text-[var(--on-surface-muted)]">
        Dialogue is transcribed in this language and the narration is written
        and spoken in it. Polly generative voice, with the neural engine as
        fallback.
      </p>
    </div>
  );
}

export default LanguageSelector;
