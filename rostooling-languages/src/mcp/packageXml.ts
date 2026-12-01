const COMMENT = /<!--[\s\S]*?-->/g;
const DEPENDENCY = /<((?:[a-z_]+_)?depend)\b[^>]*>\s*([^<\s]+)\s*<\/\1>/g;

/**
 * An existing package.xml is never overwritten, so a dependency the model gained since it was
 * written (a node or subsystem added later) would be missing. Adds the dependencies of the newly
 * generated file that the existing one does not name under any tag; every other line is kept.
 */
export function addMissingDependencies(existing: string, generated: string): string {
  const entries = (xml: string) => [...xml.replace(COMMENT, '').matchAll(DEPENDENCY)];
  const named = new Set(entries(existing).map((m) => m[2]));
  const own = /<name>\s*([^<\s]+)\s*<\/name>/.exec(existing)?.[1];
  if (own) named.add(own);
  const missing: string[] = [];
  for (const [, tag, name] of entries(generated)) {
    if (!named.has(name)) {
      named.add(name);
      missing.push(`  <${tag}>${name}</${tag}>`);
    }
  }
  // Before the closing tag, or before <export> where a package has one; a commented-out tag does not count.
  const blanked = existing.replace(COMMENT, (c) => ' '.repeat(c.length));
  const close = blanked.lastIndexOf('</package>');
  if (missing.length === 0 || close < 0) return existing;
  const exportTag = blanked.indexOf('<export');
  const target = exportTag >= 0 && exportTag < close ? exportTag : close;
  const lineStart = existing.lastIndexOf('\n', target) + 1;
  const at = existing.slice(lineStart, target).trim() === '' ? lineStart : target;
  const eol = existing.includes('\r\n') ? '\r\n' : '\n';
  const lead = at > 0 && existing[at - 1] !== '\n' ? eol : '';
  return existing.slice(0, at) + lead + missing.join(eol) + eol + existing.slice(at);
}
