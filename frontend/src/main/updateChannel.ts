import type { UpdateChannel, UpdateChannelState } from '../shared/ipc.js';

export function isUpdateChannel(value: unknown): value is UpdateChannel {
  return value === 'source' || value === 'release';
}

/** Packaged builds belong to the release channel; a checkout belongs to source updates. */
export function packagedUpdateChannel(isPackaged: boolean): UpdateChannel {
  return isPackaged ? 'release' : 'source';
}

/**
 * Initial state from the persisted preference. A missing preference follows the
 * packaged channel; a malformed value is reported as `error: 'format'` with no channel
 * chosen instead of silently pretending the package default was the user's choice.
 */
export function initialUpdateChannelState(stored: unknown, packaged: UpdateChannel): UpdateChannelState {
  if (stored === undefined || stored === null || stored === '') {
    return { channel: packaged, packagedChannel: packaged, changing: false };
  }
  if (isUpdateChannel(stored)) {
    return { channel: stored, packagedChannel: packaged, changing: false };
  }
  return { channel: null, packagedChannel: packaged, changing: false, error: 'format' };
}