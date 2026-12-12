import { Typography } from 'antd';

import { type Incident, assigneeName } from '../../api/incidents';

/** Who an incident's row says owns it, in text (ADR 0056). An assignee who has since lost edit
 *  cannot act on it, so the incident reads as unowned, naming who it was left with. */
export function AssigneeText({ incident }: { incident: Incident }) {
  const assignee = incident.assignee;
  if (assignee == null) {
    return <Typography.Text type="secondary">Unassigned</Typography.Text>;
  }
  if (incident.assignee_has_access === false) {
    return (
      <Typography.Text type="warning">
        Unowned: {assigneeName(assignee)} no longer has edit
      </Typography.Text>
    );
  }
  return <Typography.Text>{assigneeName(assignee)}</Typography.Text>;
}
