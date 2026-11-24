import { describe, expect, it } from 'vitest';
import { initialUpdateChannelState, isUpdateChannel, packagedUpdateChannel } from './updateChannel.js';

describe('update channel state', () => {
  it('follows the packaged channel when no preference was saved', () => {
    expect(initialUpdateChannelState(undefined, 'source')).toEqual({ channel: 'source', packagedChannel: 'source', changing: false });
    expect(initialUpdateChannelState(null, 'release')).toEqual({ channel: 'release', packagedChannel: 'release', changing: false });
  });

  it('keeps a valid saved channel', () => {
    expect(initialUpdateChannelState('release', 'source')).toEqual({ channel: 'release', packagedChannel: 'source', changing: false });
    expect(initialUpdateChannelState('source', 'release')).toEqual({ channel: 'source', packagedChannel: 'release', changing: false });
  });

  it('reports a malformed saved channel instead of silently choosing the package default', () => {
    expect(initialUpdateChannelState('nightly', 'release')).toEqual({ channel: null, packagedChannel: 'release', changing: false, error: 'format' });
    expect(initialUpdateChannelState(42, 'release')).toMatchObject({ channel: null, error: 'format' });
  });

  it('accepts only the two Atlas channels', () => {
    expect(isUpdateChannel('source')).toBe(true);
    expect(isUpdateChannel('release')).toBe(true);
    for (const value of ['nightly', 'stable', 'release ', '', null, 0, {}]) expect(isUpdateChannel(value)).toBe(false);
  });

  it('maps packaged builds to release and checkouts to source', () => {
    expect(packagedUpdateChannel(true)).toBe('release');
    expect(packagedUpdateChannel(false)).toBe('source');
  });
});