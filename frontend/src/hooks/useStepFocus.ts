import { useEffect, useRef } from 'react';

/** Calls `restore` whenever `step` changes after the first render: a multi-step page that swaps
 *  out the control the user just activated hands focus to the new step's heading. */
export function useStepFocus(step: string, restore: () => void) {
  const first = useRef(true);
  useEffect(() => {
    if (first.current) {
      first.current = false;
      return;
    }
    restore();
  }, [step, restore]);
}
