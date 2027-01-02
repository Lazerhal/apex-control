'use client';
import { useEffect, useRef, useState } from 'react';
import type { NexusMap, NexusTrip } from '@/lib/nexus';
import type { NexusScene } from '@/lib/nexus-scene';

type Props = {
  map: NexusMap;
  trips: NexusTrip[]; // the newest ones, a new list for each answer that had some
  moving: boolean;
  selected: string | null;
  full: boolean; // it fills what it is in, instead of having its own height
  aside: number; // pixels at each side that something else covers
  onSelect: (id: string | null) => void;
  onProblem: (problem: string) => void;
};

// The box the 3D map is drawn in. Everything it shows is in the list under it too, so it is hidden from
// screen readers. Taking it off the page gives the graphics card's memory back
export default function NexusView({ map, trips, moving, selected, full, aside, onSelect, onProblem }: Props) {
  const box = useRef<HTMLDivElement>(null);
  const [scene, setScene] = useState<NexusScene | null>(null);
  // What was there when the map came on the page happened before it: it never travels late
  const [before] = useState(trips);
  // The scene keeps calling the newest of these, without being built again
  const call = useRef({ onSelect, onProblem });
  useEffect(() => { call.current = { onSelect, onProblem }; }, [onSelect, onProblem]);

  useEffect(() => {
    let current = true;
    let made: NexusScene | null = null;
    import('@/lib/nexus-scene').then(({ NexusScene }) => {
      if (!current || !box.current) return;
      try {
        made = new NexusScene(box.current, {
          select: id => call.current.onSelect(id),
          lost: () => call.current.onProblem('3D stopped: the browser took the graphics card back. Reload the page to try again.'),
        });
      } catch (e) {
        console.error(e);
        call.current.onProblem('3D can’t run in this browser, so here is the list.');
        return;
      }
      setScene(made);
    }, (e: unknown) => {
      console.error(e);
      if (current) call.current.onProblem('The 3D map could not be loaded. Reload the page to try again.');
    });
    return () => {
      current = false;
      made?.dispose();
      setScene(null);
    };
  }, []);

  // In this order: the map is fitted into what is free, and a trip needs its link
  useEffect(() => { scene?.setAside(aside); }, [scene, aside]);
  useEffect(() => { scene?.setMap(map); }, [scene, map]);
  useEffect(() => { scene?.setMoving(moving); }, [scene, moving]);
  useEffect(() => { scene?.select(selected); }, [scene, selected]);
  useEffect(() => { if (trips !== before) scene?.travel(trips); }, [scene, trips, before]);

  return (
    <div ref={box} aria-hidden="true" style={{
      overflow: 'hidden', width: '100%',
      ...(full ? { position: 'absolute', inset: 0, height: '100%' } : { position: 'relative', aspectRatio: '8 / 7', maxHeight: 'clamp(360px, 68vh, 760px)' }),
    }} />
  );
}
