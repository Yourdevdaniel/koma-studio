import type React from "react";

import type { SettingsMcpServerCardProps } from "../SettingsMcpServerCard";
import { Field, InkToggle, Sec, inputCls } from "./primitives";

const LiveDot = ({ on }: { on: boolean }) => (
  <span aria-hidden className={`ms-2 inline-block h-2 w-2 ${on ? "blink bg-mint" : "bg-paper/20"}`} />
);

/** Local MCP server card (noir settings skin). */
export const SettingsMcpServerCardNoir = ({
  t,
  enabled,
  endpoint,
  clientCommand,
  clientConnected,
  onToggle,
}: SettingsMcpServerCardProps): React.ReactElement => (
  <Sec
    icon={<span className="font-mono text-[10px] font-bold">MCP</span>}
    title={t("settings.integrations.mcp.title")}
    desc={t("settings.integrations.mcp.description")}
    actions={<LiveDot on={enabled} />}
  >
    <div className="space-y-4">
      <InkToggle checked={enabled} onChange={onToggle} label={t("settings.integrations.mcp.enableLabel")} />
      <Field label={t("settings.integrations.mcp.endpointLabel")}>
        <input
          type="text"
          readOnly
          className={inputCls}
          value={endpoint || t("settings.integrations.mcp.endpointPending")}
        />
      </Field>
      {enabled && clientCommand && (
        <Field label={t("settings.integrations.mcp.clientCommandLabel")}>
          <input
            type="text"
            readOnly
            className={`${inputCls} font-mono`}
            value={clientCommand}
            onFocus={(e) => e.currentTarget.select()}
          />
        </Field>
      )}
      {enabled && (
        <p className="text-xs text-paper/60">
          {t(clientConnected ? "settings.integrations.mcp.clientConnected" : "settings.integrations.mcp.clientWaiting")}
        </p>
      )}
    </div>
  </Sec>
);
