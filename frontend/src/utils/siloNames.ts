/** Display name per silo id: silos sharing a name get their number, `Docs (#4)`. The first entry of an id wins. */
export function distinctSiloNames(
  silos: ReadonlyArray<{ readonly id: number; readonly name: string }>,
): Map<number, string> {
  const names = new Map<number, string>();
  for (const silo of silos) {
    if (!names.has(silo.id)) names.set(silo.id, silo.name);
  }
  const uses = new Map<string, number>();
  for (const name of names.values()) uses.set(name, (uses.get(name) ?? 0) + 1);
  return new Map([...names].map(([id, name]) => [id, (uses.get(name) ?? 0) > 1 ? `${name} (#${id})` : name]));
}
