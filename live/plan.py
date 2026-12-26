MODES=('equal','v4','fixed','v3')
HIGH=(3,4,5,9,10,11)
def repeats(i):
    return 32 if i//200 in HIGH else 1
