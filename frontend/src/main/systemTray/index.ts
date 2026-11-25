/**
 * Desktop tray/permission/shortcut/notification authority (PACK-02).
 *
 * electron.ts owns the single integration point; these modules stay pure and
 * testable: every Electron API is injected (native tray setters, global
 * shortcut adapter, systemPreferences adapter, clock and window focus).
 */
export {
  TRAY_MIN_INTERVAL_MS,
  TrayController,
  trayIconFingerprint,
  trayMenuFingerprint,
  type TrayControllerDeps,
  type TrayControllerStats,
  type TrayIconView,
  type TrayMenuClickItem,
  type TrayMenuItemTemplate,
  type TrayMenuTemplate,
  type TrayRuntimeState,
  type TrayView,
} from './trayController.js';

export {
  PermissionGate,
  type MediaAccessFailure,
  type MediaAccessRequest,
  type MediaAccessResult,
  type MediaAccessSuccess,
  type MediaDenyReason,
  type MediaKind,
  type MediaPermissionRequest,
  type MediaRequestDecision,
  type PermissionAuditEvent,
  type PermissionGateOptions,
  type PermissionPlatformAdapter,
  type PermissionStatus,
} from './permissionGate.js';

export {
  PLATFORM_RESERVED_ACCELERATORS,
  RESERVED_ACCELERATORS,
  ShortcutRegistry,
  acceleratorSignature,
  validateAccelerator,
  type AcceleratorValidation,
  type AcceleratorValidationCode,
  type GlobalShortcutAdapter,
  type ShortcutEntry,
  type ShortcutRegistrationResult,
  type ShortcutRegistrationStatus,
  type ShortcutRegistryOptions,
} from './shortcutRegistry.js';

export {
  NotificationPolicy,
  isQuietTimeAt,
  notificationDedupeKey,
  type CompletionNotificationMode,
  type NotificationDecision,
  type NotificationInput,
  type NotificationKind,
  type NotificationLevel,
  type NotificationPolicyOptions,
  type NotificationPreferences,
  type NotificationSuppressionReason,
} from './notificationPolicy.js';