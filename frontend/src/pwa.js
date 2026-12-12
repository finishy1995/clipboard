import { useEffect, useRef, useState } from 'react';

const version = document.querySelector('meta[name="memory-version"]').content;

export function useShellUpdates(holdsInput) {
  const registration = useRef(null);
  const [available, setAvailable] = useState(false);
  useEffect(() => {
    if (!('serviceWorker' in navigator)) return;
    const workers = navigator.serviceWorker;
    let controller = workers.controller;
    const change = () => {
      if (controller && workers.controller && controller !== workers.controller) setAvailable(true);
      controller = workers.controller;
    };
    const visible = () => {
      if (document.visibilityState === 'visible') registration.current?.update().catch(() => {});
    };
    workers.addEventListener('controllerchange', change);
    document.addEventListener('visibilitychange', visible);
    workers.register(`/service-worker.js?v=${version}`, { updateViaCache: 'none' }).then(worker => {
      registration.current = worker;
      return worker.update();
    }).catch(() => {});
    return () => {
      workers.removeEventListener('controllerchange', change);
      document.removeEventListener('visibilitychange', visible);
    };
  }, []);
  useEffect(() => {
    if (available && !holdsInput) location.reload();
  }, [available, holdsInput]);
  return { available, check: () => registration.current?.update() };
}

export function useInstall() {
  const [prompt, setPrompt] = useState(null);
  const [installed, setInstalled] = useState(() => navigator.standalone || matchMedia('(display-mode: standalone)').matches);
  useEffect(() => {
    const offer = event => { event.preventDefault(); setPrompt(event); };
    const finish = () => { setInstalled(true); setPrompt(null); };
    window.addEventListener('beforeinstallprompt', offer);
    window.addEventListener('appinstalled', finish);
    return () => {
      window.removeEventListener('beforeinstallprompt', offer);
      window.removeEventListener('appinstalled', finish);
    };
  }, []);
  return {
    installed,
    async promptInstall() {
      if (!prompt) return false;
      await prompt.prompt();
      const result = await prompt.userChoice;
      setPrompt(null);
      if (result.outcome === 'accepted') setInstalled(true);
      return true;
    },
  };
}
