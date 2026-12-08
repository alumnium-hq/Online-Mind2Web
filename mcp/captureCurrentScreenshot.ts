import { StaleAccessibilityTreeError } from "./StaleAccessibilityTreeError.ts";

/** Retry only an observational capture whose document changed during capture. */
export async function captureCurrentScreenshot(
  capture: () => Promise<string>,
  settle: () => Promise<unknown>,
  onRetry: (error: Error) => void,
  atomicCapture?: () => Promise<string>,
): Promise<string> {
  try {
    return await capture();
  } catch (error) {
    if (!isDocumentChange(error)) throw error;
    onRetry(error);
    await settle();
    try {
      return await capture();
    } catch (error) {
      if (!isDocumentChange(error) || !atomicCapture)
        throw error;
      return atomicCapture();
    }
  }
}

/** A navigation between waiter samples has no live document to inspect yet. */
export async function readCurrentSnapshot<T>(
  snapshot: () => Promise<T>,
): Promise<T | null> {
  try {
    return await snapshot();
  } catch (error) {
    if (!isNavigationError(error)) throw error;
    return null;
  }
}

function isDocumentChange(error: unknown): error is Error {
  return error instanceof StaleAccessibilityTreeError || isNavigationError(error);
}

function isNavigationError(error: unknown): error is Error {
  return (
    error instanceof Error &&
    /^(?:evaluate(?:Handle)?: )?Execution context was destroyed, most likely because of a navigation(?:[.\n]|$)/.test(
      error.message,
    )
  );
}
