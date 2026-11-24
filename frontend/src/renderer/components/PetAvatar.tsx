import { useState, type CSSProperties } from 'react';
import './pet-avatar.css';

export type PetAppearance = { name: string; emoji: string; color: string; avatar_url?: string };

export function PetAvatar({ pet, apiBaseUrl }: { pet?: PetAppearance; apiBaseUrl: string }) {
  const [failedImage, setFailedImage] = useState('');
  const src = pet?.avatar_url ? apiBaseUrl + pet.avatar_url : '';
  return <span className="pet-avatar" aria-hidden="true" style={{ '--pet-color': pet?.color ?? '#8277f4' } as CSSProperties}>
    {src && failedImage !== src ? <img src={src} alt="" draggable={false} onError={() => setFailedImage(src)} /> : (pet?.emoji || '🐈')}
  </span>;
}
