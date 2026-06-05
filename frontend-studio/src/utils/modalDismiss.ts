import { MouseEvent, useCallback, useEffect, useRef } from 'react';

const openModalStack: symbol[] = [];

const removeModal = (id: symbol) => {
  const index = openModalStack.lastIndexOf(id);
  if (index >= 0) {
    openModalStack.splice(index, 1);
  }
};

const isTopModal = (id: symbol) => openModalStack[openModalStack.length - 1] === id;

export const hasOpenModal = () => openModalStack.length > 0;

export function useTopModalDismiss(open: boolean, onClose: () => void) {
  const modalIdRef = useRef<symbol | null>(null);
  if (!modalIdRef.current) {
    modalIdRef.current = Symbol('modal');
  }

  const onCloseRef = useRef(onClose);
  useEffect(() => {
    onCloseRef.current = onClose;
  }, [onClose]);

  useEffect(() => {
    const modalId = modalIdRef.current;
    if (!modalId) {
      return;
    }

    if (!open) {
      removeModal(modalId);
      return;
    }

    removeModal(modalId);
    openModalStack.push(modalId);

    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key !== 'Escape' || !isTopModal(modalId)) {
        return;
      }
      event.preventDefault();
      event.stopPropagation();
      onCloseRef.current();
    };

    window.addEventListener('keydown', handleKeyDown);
    return () => {
      window.removeEventListener('keydown', handleKeyDown);
      removeModal(modalId);
    };
  }, [open]);

  const handleBackdropClick = useCallback((event: MouseEvent<HTMLElement>) => {
    if (!modalIdRef.current || event.target !== event.currentTarget || !isTopModal(modalIdRef.current)) {
      return;
    }
    onCloseRef.current();
  }, []);

  return { handleBackdropClick };
}
