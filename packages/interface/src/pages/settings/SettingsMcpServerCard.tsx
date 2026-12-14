import type { JSX } from "react";

import type { useI18n } from "../../i18n";

type TranslationFn = ReturnType<typeof useI18n>["t"];

export interface SettingsMcpServerCardProps {
  t: TranslationFn;
  enabled: boolean;
  endpoint: string;
  clientCommand: string;
  clientConnected: boolean;
  onToggle: (enabled: boolean) => void;
}

/** Local MCP server card (classic settings skin). */
export const SettingsMcpServerCard = ({
  t,
  enabled,
  endpoint,
  clientCommand,
  clientConnected,
  onToggle,
}: SettingsMcpServerCardProps): JSX.Element => (
  <section className="koma-integ-card">
    <div className="koma-integ-card__head">
      <div className="koma-integ-card__title-group">
        <h3 className="koma-integ-card__title">
          {t("settings.integrations.mcp.title")}
          <span className={`koma-integ-status${enabled ? " koma-integ-status--on" : " koma-integ-status--off"}`} />
        </h3>
        <p className="koma-integ-card__desc">{t("settings.integrations.mcp.description")}</p>
      </div>
    </div>
    <div className="koma-integ-body">
      <label className="flex items-center gap-2 text-xs">
        <input type="checkbox" checked={enabled} onChange={(e) => onToggle(e.target.checked)} />
        <span>{t("settings.integrations.mcp.enableLabel")}</span>
      </label>
      <div className="koma-ig-field">
        <label className="koma-ig-field__label">{t("settings.integrations.mcp.endpointLabel")}</label>
        <input
          type="text"
          readOnly
          className="koma-ig-field__input"
          value={endpoint || t("settings.integrations.mcp.endpointPending")}
        />
      </div>
      {enabled && clientCommand && (
        <div className="koma-ig-field">
          <label className="koma-ig-field__label">{t("settings.integrations.mcp.clientCommandLabel")}</label>
          <input
            type="text"
            readOnly
            className="koma-ig-field__input font-mono"
            value={clientCommand}
            onFocus={(e) => e.currentTarget.select()}
          />
        </div>
      )}
      {enabled && (
        <p className="text-xs opacity-70">
          {t(clientConnected ? "settings.integrations.mcp.clientConnected" : "settings.integrations.mcp.clientWaiting")}
        </p>
      )}
    </div>
  </section>
);
