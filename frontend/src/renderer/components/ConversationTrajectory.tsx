import { t } from '../services/i18n';
import type { ComponentProps } from 'react';
import TrajectoryPanel from '../shell/panels/TrajectoryPanel';
import '../theme/theme.css';

export default function ConversationTrajectory(props: ComponentProps<typeof TrajectoryPanel>) {
  return <section aria-label={t("会话轨迹")} data-atlas-inspector data-inspector-slot="trajectory"
    className="mx-auto w-full max-w-[740px] py-3">
    <TrajectoryPanel key={props.conversationId} {...props} />
  </section>;
}
