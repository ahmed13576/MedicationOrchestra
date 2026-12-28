/// Display helpers for backend schedule status.
///
/// The client never invents `verified`. A missing payload is empty, not verified.
library;

String scheduleStatusFromBackend(Map<String, dynamic>? schedule) {
  if (schedule == null) return '';
  return schedule['schedule_status']?.toString() ?? '';
}

bool shouldPlanDoseReminders({
  required bool stale,
  required List<dynamic> doseTimes,
}) {
  if (stale) return false;
  return doseTimes.isNotEmpty;
}
