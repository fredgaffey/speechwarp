def align(ref, hyp):
    """Levenshtein alignment; per ref word: ('hit'|'sub'|'del', hyp word or None)."""
    n,m=len(ref),len(hyp); D=[[0]*(m+1) for _ in range(n+1)]
    for i in range(n+1): D[i][0]=i
    for j in range(m+1): D[0][j]=j
    for i in range(1,n+1):
        for j in range(1,m+1):
            D[i][j]=min(D[i-1][j]+1,D[i][j-1]+1,D[i-1][j-1]+(ref[i-1]!=hyp[j-1]))
    i,j,out=n,m,[None]*n
    while i>0 or j>0:
        if i>0 and j>0 and D[i][j]==D[i-1][j-1]+(ref[i-1]!=hyp[j-1]):
            out[i-1]=('hit' if ref[i-1]==hyp[j-1] else 'sub', hyp[j-1]); i-=1; j-=1
        elif i>0 and D[i][j]==D[i-1][j]+1: out[i-1]=('del',None); i-=1
        else: j-=1
    return out
FUNCTION = set("""a an the and or but nor so yet for of in on at to from by with about as into onto upon over under
above below between through during before after since until than then that this these those there here which who whom
whose what when where why how whether if though although because while i me my mine we us our ours you your yours he
him his she her hers it its they them their theirs myself yourself himself herself itself ourselves themselves one
is am are was were be been being have has had having do does did doing will would shall should can could may might
must not no nor any some all each every both either neither such only own same other another more most very too just
also even still again ever never now oh well up down out off s t d ll re ve m""".split())



def lev_align(a, b):
    """Pairs (x, y) aligning sequences a and b; None for a gap."""
    n, m = len(a), len(b); D = [[0]*(m+1) for _ in range(n+1)]
    for i in range(n+1): D[i][0] = i
    for j in range(m+1): D[0][j] = j
    for i in range(1, n+1):
        for j in range(1, m+1):
            D[i][j] = min(D[i-1][j]+1, D[i][j-1]+1, D[i-1][j-1]+(a[i-1] != b[j-1]))
    i, j, out = n, m, []
    while i > 0 or j > 0:
        if i > 0 and j > 0 and D[i][j] == D[i-1][j-1]+(a[i-1] != b[j-1]): out.append((a[i-1], b[j-1])); i -= 1; j -= 1
        elif i > 0 and D[i][j] == D[i-1][j]+1: out.append((a[i-1], None)); i -= 1
        else: out.append((None, b[j-1])); j -= 1
    return out[::-1]
