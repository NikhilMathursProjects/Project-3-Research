
class Solution:
    def __init__(self):
        self.prime_counts = {}   # remembers answers already computed (server state)

    #dynamic variable allocation not need for now
    def Sol_APIA(self, a: int,b: int):     # only 1 api , APIA for now . just does sum , need to generate lots of data for this and then run the thing
        return a + b

    def Sol_APIB(self, n: int):            # counts primes up to n (compute heavy), cached per n
        if n in self.prime_counts:
            return self.prime_counts[n]
        is_prime = [True] * (n + 1)
        count = 0
        for i in range(2, n + 1):
            if is_prime[i]:
                count += 1
                for multiple in range(i * i, n + 1, i):
                    is_prime[multiple] = False
        self.prime_counts[n] = count
        return count
    