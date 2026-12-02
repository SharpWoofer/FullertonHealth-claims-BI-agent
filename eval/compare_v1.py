"""Compare agent answers using the original v1 scorer for an apples-to-apples baseline."""
import run_eval as current

def compare(question, answer, reference):  # noqa: F811
    if question.get('_reference_error'):
        return False, f"reference SQL failed: {question['_reference_error']}"
    expect=question['expect']; kind=expect['type']
    if kind=='status':
        status=answer.get('status'); accepted=expect['status']
        return (status in accepted, f"status={status}" if status in accepted else f"status={status}, expected one of {accepted}")
    if answer.get('status')!='answered':
        return False, f"status={answer.get('status')}: {str(answer.get('answer'))[:120]}"
    cells=current._all_cells(answer.get('tables'))
    if kind=='value':
        if reference is None or not reference: return False,"reference SQL produced no rows"
        expected=reference[0][expect.get('column',0)]
        for cell in cells:
            if isinstance(cell,(int,float)) and not isinstance(cell,bool) and current._close(cell,expected): return True,f"{cell} == {expected}"  # noqa: F405
            if isinstance(cell,str) and str(expected) in cell: return True,f"found {expected} in text"
        return False,f"expected {expected}, tables have {cells[:8]}"
    if kind=='rows':
        if reference is None: return False,"no reference SQL"
        refs=[]; got_rows=current._row_cells(answer.get('tables'))
        # v1 required group labels in column 0 and exact group count.
        labels=[str(r[0]).strip().lower().rstrip('.') for r in reference]
        first=[row[0] for row in got_rows if row]
        missing=[label for label in labels if label not in {str(x).strip().lower().rstrip('.') for x in first}]
        if missing: return False,f"missing groups {missing[:4]} (got {first[:6]})"
        if len(got_rows)!=len(labels): return False,f"{len(got_rows)} groups returned, expected {len(labels)}"
        refnums=[c for row in reference for c in row[1:] if isinstance(c,(int,float)) and not isinstance(c,bool)]
        nums=[c for c in cells if isinstance(c,(int,float)) and not isinstance(c,bool)]
        absent=[n for n in refnums if not any(current._close(n,g) for g in nums)]  # noqa: F405
        return (not absent, f"{len(labels)} groups matched" if not absent else f"{len(absent)} reference figures absent, e.g. {absent[:3]}")
    return False,f"unknown expectation type {kind!r}"
