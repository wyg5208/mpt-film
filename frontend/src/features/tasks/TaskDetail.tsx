import { useQuery } from "@tanstack/react-query";
import { api } from "../../api/client";
import { useI18n } from "../../i18n";
import { musicLabel } from "../config/catalog";
import { LogPanel } from "../logs/LogRail";
import { VideoPreview } from "./VideoPreview";

type TaskWarning = {
  code?: string;
  video_index?: number;
  count?: number;
  fitted_bars?: number;
  fitted_seconds?: number;
  facts?: string[];
  primary?: string;
  source?: string;
};

type TaskDetailData = {
  task_id: string;
  state: number;
  progress?: number;
  videos?: string[];
  subjects?: string[];
  warnings?: TaskWarning[];
};

// 任务警告与 Streamlit 渲染链（webui/Main.py）同口径：已知 code 走 i18n 文案，
// 未知 code 原样兜底，绝不静默丢掉一条警告。配乐被按视频实际时长改写小节数时，
// 详细事实（截断丢内容还是重复整曲）由 fit 报告原样给出。
function TaskWarnings({ warnings }: { warnings: TaskWarning[] }) {
  const { t } = useI18n();
  if (!warnings.length) return null;
  return (
    <>
      {warnings.map((warning, i) => {
        const code = String(warning.code ?? "");
        const index = warning.video_index ?? "";
        let text: string;
        switch (code) {
          case "batch_materials_reused":
            text = t("Batch Material Reuse Warning", {
              index,
              count: warning.count ?? 0,
            });
            break;
          case "sonilo_bgm_failed":
            text = t("Sonilo BGM Fallback Warning", { index });
            break;
          case "elevenlabs_bgm_failed":
            text = t("ElevenLabs BGM Fallback Warning", { index });
            break;
          case "score_synth_bgm_failed":
            text = t("Score Synth BGM Fallback Warning", { index });
            break;
          case "score_synth_bgm_fitted":
            text = t("Score Synth BGM Fitted Warning", {
              index,
              bars: warning.fitted_bars ?? "",
              seconds: warning.fitted_seconds ?? "",
            });
            break;
          case "music_source_switched":
            text = t("Music Source Switched Warning", {
              index,
              primary: musicLabel(String(warning.primary ?? ""), t),
              source: musicLabel(String(warning.source ?? ""), t),
            });
            break;
          case "music_all_sources_failed":
            text = t("Music All Sources Failed Warning", { index });
            break;
          case "music_mix_failed":
            text = t("Music Mix Failed Warning", { index });
            break;
          default:
            text = JSON.stringify(warning);
        }
        const facts = Array.isArray(warning.facts) ? warning.facts : [];
        return (
          <div key={`${code}-${i}`}>
            <p className="warning">{text}</p>
            {facts.length > 0 && (
              <p className="muted">{facts.map((fact) => String(fact)).join("\n\n")}</p>
            )}
          </div>
        );
      })}
    </>
  );
}

export function TaskDetail({ taskId }: { taskId: string }) {
  const { data } = useQuery({
    queryKey: ["task", taskId],
    queryFn: () => api.get<TaskDetailData>(`/tasks/${taskId}`),
    refetchInterval: 5000,
  });
  const videos = data?.videos ?? [];

  return (
    <div className="detail">
      <div className="card">
        <h2>Task {taskId.slice(0, 8)}</h2>
        <p className="muted mono">{taskId}</p>
        <p>
          state: <strong>{data?.state ?? "…"}</strong> · progress: {data?.progress ?? 0}%
        </p>
        <TaskWarnings warnings={data?.warnings ?? []} />
        {videos.map((v) => (
          <div key={v} className="video-block">
            <VideoPreview path={v} />
            <a className="btn ghost" href={undefined} onClick={(e) => e.preventDefault()}>
              {v}
            </a>
          </div>
        ))}
      </div>
      <LogPanel taskId={taskId} />
    </div>
  );
}
