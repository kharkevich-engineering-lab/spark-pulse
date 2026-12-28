/** The address of a recipe's page. An id may hold a slash (`bundled/…`), which
 *  stays one in the address; everything else in it is escaped. */
export function recipePath(id: string): string {
  return `/recipes/${id.split("/").map(encodeURIComponent).join("/")}`;
}
