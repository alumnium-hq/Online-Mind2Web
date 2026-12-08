/** Document changed while a legacy benchmark diagnostic captured an image. */
export class StaleAccessibilityTreeError extends Error {
  constructor() {
    super("Accessibility document changed during screenshot capture");
    this.name = "StaleAccessibilityTreeError";
  }
}
