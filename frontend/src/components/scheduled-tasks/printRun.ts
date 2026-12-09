const PRINT_ROOT_ID = 'run-print-root';
const PRINTING_CLASS = 'run-printing';
const IMAGE_WAIT_MS = 5000;

function waitForImages(root: HTMLElement): Promise<void> {
  const pending = Array.from(root.querySelectorAll('img'))
    .filter((img) => !img.complete)
    .map((img) => new Promise<void>((resolve) => {
      img.addEventListener('load', () => resolve(), { once: true });
      img.addEventListener('error', () => resolve(), { once: true });
    }));
  const timeout = new Promise<void>((resolve) => { globalThis.setTimeout(resolve, IMAGE_WAIT_MS); });
  return Promise.race([Promise.all(pending).then(() => undefined), timeout]);
}

/**
 * Opens the browser print dialog ("Save as PDF") with only `source` on the page.
 *
 * The app shell is a fixed-height, overflow-hidden layout, so printing it in
 * place would clip the report to one screen. Instead the already-rendered
 * report (images resolved, signed URLs loaded) is cloned into a body-level
 * container that the print stylesheet in index.css shows alone. Elements
 * marked `data-print-exclude` (buttons) are dropped from the copy.
 * `documentTitle` becomes the default PDF file name.
 */
export async function printElement(source: HTMLElement, documentTitle: string): Promise<void> {
  document.getElementById(PRINT_ROOT_ID)?.remove();
  const root = document.createElement('div');
  root.id = PRINT_ROOT_ID;
  const copy = source.cloneNode(true) as HTMLElement;
  copy.querySelectorAll('[data-print-exclude]').forEach((element) => element.remove());
  root.appendChild(copy);
  document.body.appendChild(root);

  const previousTitle = document.title;
  const cleanup = () => {
    root.remove();
    document.documentElement.classList.remove(PRINTING_CLASS);
    document.title = previousTitle;
  };
  globalThis.addEventListener('afterprint', cleanup, { once: true });

  document.title = documentTitle;
  document.documentElement.classList.add(PRINTING_CLASS);
  await waitForImages(root);
  globalThis.print();
}
